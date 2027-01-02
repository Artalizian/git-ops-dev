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

"""Run state and git operations of the ``integrate`` pipeline.

Every step of the pipeline is its own script, so what they share is a state file
in the repository's git directory, keyed by the run that surveyed the branches.
The survey hands that key to every later node, so a continued run, which has a
new run id, finds the same state.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pipeline_ops

AGENT = "agent"
OFF = "off"

MERGED = "merged"
ASSISTED = "merged with help from an agent"
SET_ASIDE = "set aside"

_STATE_DIRECTORY = "artalized-integrate"
_WORKTREE_PARENT = Path(".worktrees") / "artalized-integrate"
_BRANCH_PREFIX = "artalized-integrate"
_DIALOG_POLL_SECONDS = 0.2


def run_key() -> str:
    """Return the key under which the surveying run keeps its state."""
    run_id = os.environ.get("ARTALIZED_RUN_ID", "").strip()
    if not run_id:
        raise pipeline_ops.PlanError("the engine provided no run id")
    return run_id


def state_directory(key: str) -> Path:
    """Return the run's directory inside the repository's git directory."""
    if not re.fullmatch(r"[\w-]+", key):
        raise pipeline_ops.PlanError(f"'{key}' is not a state key")
    common = pipeline_ops.git("rev-parse", "--git-common-dir").strip()
    return (pipeline_ops.workspace_root() / common).resolve() / _STATE_DIRECTORY / key


def save_state(state: dict[str, Any]) -> None:
    directory = state_directory(state["key"])
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "state.json").write_text(json.dumps(state, indent=2))


def load_state(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the state that the payload's ``state`` key names."""
    path = state_directory(str(payload.get("state") or "").strip()) / "state.json"
    if not path.is_file():
        raise pipeline_ops.PlanError("the state of this integration is gone; start a new run")
    return json.loads(path.read_text())


def write_outputs(**outputs: Any) -> None:
    """Record the node's typed outputs."""
    Path(os.environ["ARTALIZED_OUTPUT_FILE"]).write_text(json.dumps(outputs))


def ask(prompt: str, choices: list[str]) -> str:
    """Suspend the run on a question and return the answer."""
    directory = os.environ.get("ARTALIZED_DIALOG_DIR", "")
    if not directory:
        raise pipeline_ops.PlanError("no dialog channel; the node must be declared interactive")
    request = {"prompt": prompt, "type": "choice", "choices": choices}
    (Path(directory) / "request.json").write_text(json.dumps(request))
    response = Path(directory) / "response.json"
    while not response.is_file():
        time.sleep(_DIALOG_POLL_SECONDS)
    answer = str(json.loads(response.read_text()).get("response", "")).strip()
    response.unlink()
    return answer


def resolve_commit(name: str) -> str:
    completed = pipeline_ops.git_status("rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
    if name.startswith("-") or completed.returncode != 0:
        raise pipeline_ops.PlanError(f"'{name}' is not a branch or commit of this repository")
    return completed.stdout.strip()


def is_ancestor(ancestor: str, descendant: str, directory: Path | None = None) -> bool:
    completed = pipeline_ops.git_status(
        "merge-base", "--is-ancestor", ancestor, descendant, directory=directory
    )
    return completed.returncode == 0


def merge_base(first: str, second: str) -> str | None:
    completed = pipeline_ops.git_status("merge-base", first, second)
    return completed.stdout.strip() if completed.returncode == 0 else None


def changed_files(before: str, after: str, directory: Path | None = None) -> list[str]:
    """Return the paths that differ between two commits or trees; a rename counts as both."""
    listing = pipeline_ops.git(
        "diff", "--name-only", "--no-renames", "-z", before, after, directory=directory
    )
    return [path for path in listing.split("\0") if path]


def tree_files(tree: str) -> set[str]:
    listing = pipeline_ops.git("ls-tree", "-r", "--name-only", "-z", tree)
    return {path for path in listing.split("\0") if path}


def trial_merge(first: str, second: str) -> list[str]:
    """Return the files that collide when two commits merge, touching no working tree."""
    completed = pipeline_ops.git_status(
        "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", first, second
    )
    if completed.returncode not in (0, 1):
        raise pipeline_ops.PlanError(f"trial merge failed: {completed.stderr.strip()}")
    # The first field is the tree of the trial merge.
    files = [path for path in completed.stdout.split("\0")[1:] if path]
    return files if completed.returncode == 1 else []


def integration_branch_name(target: str, commits: list[str]) -> str:
    """Return a branch name that the same commits give again, unless it is taken."""
    digest = hashlib.sha256("\n".join(commits).encode()).hexdigest()[:8]
    base = f"{_BRANCH_PREFIX}/{target}-{digest}"
    name, attempt = base, 1
    while (
        pipeline_ops.git_status("rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode
        == 0
    ):
        attempt += 1
        name = f"{base}-{attempt}"
    return name


def _worktree_parent() -> Path:
    return pipeline_ops.workspace_root() / _WORKTREE_PARENT


def worktree_path(key: str) -> Path:
    return _worktree_parent() / key


def add_worktree(key: str, branch: str, commit: str | None = None) -> Path:
    """Open *branch*, created at *commit* when one is given, in the run's own worktree."""
    parent = _worktree_parent()
    parent.mkdir(parents=True, exist_ok=True)
    (parent / ".gitignore").write_text("*\n")
    worktree = worktree_path(key)
    if commit is None:
        pipeline_ops.git("worktree", "add", str(worktree), branch)
    else:
        pipeline_ops.git("worktree", "add", "-b", branch, str(worktree), commit)
    return worktree


def add_detached_worktree(key: str, commit: str) -> Path:
    """Open *commit* in the run's own worktree, without moving any branch."""
    worktree = worktree_path(key)
    pipeline_ops.git("worktree", "add", "--detach", str(worktree), commit)
    return worktree


def ensure_worktree(state: dict[str, Any]) -> bool:
    """Open the run's worktree again if it is gone; return whether it was."""
    if Path(state["worktree"]).is_dir():
        return False
    pipeline_ops.git("worktree", "prune")
    add_worktree(state["key"], state["integration_branch"])
    return True


def remove_worktree(worktree: Path) -> None:
    pipeline_ops.git_status("worktree", "remove", "--force", str(worktree))
    shutil.rmtree(worktree, ignore_errors=True)
    (worktree.parent / f"{worktree.name}-briefing.md").unlink(missing_ok=True)
    pipeline_ops.git("worktree", "prune")


def _is_key_of_a_run(name: str) -> bool:
    """Say whether a run of this repository keeps its state under *name*.

    A run saves its state in its first step, before it opens a worktree, and
    names the worktree and the briefing after the same key.
    """
    return bool(re.fullmatch(r"[\w-]+", name)) and (state_directory(name) / "state.json").is_file()


def remove_stale_worktrees() -> None:
    """Remove what cancelled or broken runs left behind, and nothing else in that folder.

    The pipeline's run lane admits one run at a time, so while a new run surveys, no
    other run of it is working or waiting.
    """
    parent = _worktree_parent()
    if parent.is_dir():
        for path in parent.iterdir():
            # No run makes a link, and removing through one would leave the folder.
            if path.is_symlink():
                continue
            if path.is_dir() and _is_key_of_a_run(path.name):
                remove_worktree(path)
            elif path.name.endswith("-briefing.md") and _is_key_of_a_run(
                path.name.removesuffix("-briefing.md")
            ):
                path.unlink(missing_ok=True)


@contextlib.contextmanager
def removing_worktree_on_failure(worktree: Path, commit: str | None = None) -> Iterator[None]:
    """Remove the worktree when the block fails, first returning its branch to *commit*."""
    try:
        yield
    except BaseException:
        if commit is not None:
            pipeline_ops.git_status("reset", "--hard", "--quiet", commit, directory=worktree)
        remove_worktree(worktree)
        raise


def delete_branch(branch: str, commit: str) -> str:
    """Delete *branch* if it is still at *commit* and no worktree has it; else say why not."""
    listing = pipeline_ops.git("worktree", "list", "--porcelain")
    if f"branch refs/heads/{branch}" in listing.splitlines():
        return f"'{branch}' was kept: it is checked out."
    if pipeline_ops.git_status("update-ref", "-d", f"refs/heads/{branch}", commit).returncode:
        return f"'{branch}' was kept: it no longer is at the integration result."
    return ""


def restore(worktree: Path) -> None:
    """Drop whatever a test run left behind, keeping what is staged and what is ignored."""
    pipeline_ops.git("checkout", "--", ".", directory=worktree)
    pipeline_ops.git("clean", "-fdq", directory=worktree)


def reset(worktree: Path, commit: str) -> None:
    """Return the worktree to *commit*, leaving any merge in progress.

    Ignored files go too: what a set-aside branch built must not serve a later one.
    """
    pipeline_ops.git("reset", "--hard", "--quiet", commit, directory=worktree)
    pipeline_ops.git("clean", "-fdxq", directory=worktree)


def snapshot_tree(worktree: Path, key: str) -> str:
    """Return the tree of the worktree as it is, conflict markers included.

    A copy of the index is used, so that a merge in progress keeps its own.
    """
    index = (
        worktree / pipeline_ops.git("rev-parse", "--git-path", "index", directory=worktree).strip()
    )
    scratch = state_directory(key) / "snapshot.index"
    shutil.copyfile(index, scratch)
    environment = {**os.environ, "GIT_INDEX_FILE": str(scratch)}
    for arguments in (["add", "-A"], ["write-tree"]):
        completed = subprocess.run(
            ["git", "-C", str(worktree), *arguments],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        if completed.returncode != 0:
            raise pipeline_ops.PlanError(f"snapshot failed: {completed.stderr.strip()}")
    scratch.unlink()
    return completed.stdout.strip()
