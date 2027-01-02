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

"""Shared logic for the pack's pipeline node scripts.

Every git node the two pipelines reference is a small script that reads its
resolved inputs from stdin and writes its result to stdout. What they have in
common lives here: reading the input envelope, resolving the operation from the
pack's topology configuration, and the checks that nothing stands in the way of
the write.

The operation is derived, never accepted. A caller names a branch and a
direction; which branch it integrates with, and whether that lands as a merge, a
squash or a rebase, is the topology configuration's answer -- the same answer
the rendered graph labels the edge with.
"""

import contextlib
import errno
import fcntl
import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import branch_topology

INTEGRATE = "integrate"
UPDATE = "update"

MERGE = "merge"
SQUASH = "squash"
REBASE = "rebase"

# When a run asks a person before it writes.
ASK_WHEN_UNSURE = "when_unsure"
ASK_ALWAYS = "always"
ASK_NEVER = "never"

_NAMED_CONFLICTS = 5
_NAMED_FILES_IN_THE_WAY = 5

WRITE_LOCK_NAME = "branch-ops-write.lock"

_MERGE_TREE_CONFLICT_RETURNCODE = 1
_MERGE_TREE_USAGE_RETURNCODE = 128

# What git keeps in a working tree's git directory while an operation is open
# there, with the name a refusal gives it. The first one found is named, so a
# patch series is told apart from a rebase, and one cherry-pick from a series.
_OPERATION_MARKERS = (
    ("rebase-merge", "rebase"),
    ("rebase-apply/applying", "patch series (git am)"),
    ("rebase-apply", "rebase"),
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
    ("sequencer", "cherry-pick or revert"),
    ("BISECT_LOG", "bisect"),
)

# These two are refs, which git does not keep as files in every repository.
_OPERATION_REFERENCES = ("CHERRY_PICK_HEAD", "REVERT_HEAD")

# Where a rebase and a bisect record the branch they took HEAD off.
_DETACHING_OPERATIONS = (
    ("rebase-merge/head-name", "rebase"),
    ("rebase-apply/head-name", "rebase"),
    ("BISECT_START", "bisect"),
)


class PlanError(Exception):
    """An operation that cannot be resolved against this repository."""


class WorkspaceBusy(PlanError):
    """Another supervised write holds the workspace's single write slot.

    Contention is a scheduling condition rather than an environment fault, and a
    node treats the two differently -- a refused slot says nothing is wrong with
    the workspace, while an unreadable repository or an untakeable lock says the
    node could not look at it at all. Carrying that distinction on the exception
    keeps it from being inferred from an errno further up.
    """


def workspace_root() -> Path:
    """Return the workspace the node runs against.

    A script node is executed with the workspace as its working directory, and
    the pack reads exactly that repository -- the one the `git.refs` watch
    observes -- so the working directory is the whole answer.
    """
    return Path.cwd().resolve()


def git_directory() -> Path:
    """Return the workspace repository's git directory.

    The write lock lives here rather than in the worktree: it is present in every
    repository, it is never part of the working tree a supervised write mutates,
    and it is never reported by `git status`.
    """
    completed = _git(workspace_root(), "rev-parse", "--absolute-git-dir")
    if completed.returncode != 0:
        raise PlanError(f"the workspace is not a git repository: {completed.stderr.strip()}")
    return Path(completed.stdout.strip())


def _describe_holder(descriptor: int) -> str:
    """Return the description the current holder recorded, for the refusal message.

    The record is diagnostic only: it is read after the acquisition has already
    been refused, so a missing, truncated or unparseable record never changes
    the decision -- it only costs the refusal its detail.
    """
    try:
        with open(descriptor, "r", encoding="utf-8", closefd=False) as handle:
            record = json.loads(handle.read())
    except (OSError, ValueError):
        return "unknown"
    if not isinstance(record, dict):
        return "unknown"
    return str(record.get("description", "unknown"))


def _take_lock(path: Path, description: str) -> int:
    """Return a descriptor holding *path*'s advisory lock, or raise PlanError.

    Ownership is the kernel's answer, not one inferred from the file's content:
    `flock` is granted to exactly one descriptor at a time and is released when
    the holder closes it or dies, whatever pid namespace it ran in. So there is
    no liveness heuristic to get wrong, no stale file to reclaim, and no window
    in which the lock path exists without a holder having been decided.

    Only a refused grant is contention. Every other failure -- a lock path that
    cannot be opened at all, a `flock` refused for a reason other than a live
    holder, a record that cannot be written -- is an environment fault, and each
    is translated into a plain PlanError here rather than escaping as a bare
    OSError a caller would have to classify by errno.
    """
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as error:
        raise PlanError(f"the workspace write lock could not be opened: {error}") from None
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno not in (errno.EACCES, errno.EAGAIN):
            os.close(descriptor)
            raise PlanError(f"the workspace write lock could not be taken: {error}") from None
        holder = _describe_holder(descriptor)
        os.close(descriptor)
        raise WorkspaceBusy(
            f"another supervised write is in progress ({holder}); "
            "this run will not touch the working tree while it holds the workspace"
        ) from None
    try:
        os.ftruncate(descriptor, 0)
        os.write(
            descriptor,
            json.dumps({"pid": os.getpid(), "description": description}).encode("utf-8"),
        )
    except OSError as error:
        # The grant is already held on this descriptor, so it has to be closed
        # here: leaking it would hold the workspace's single write slot for the
        # life of the process while no block is running under it.
        os.close(descriptor)
        raise PlanError(f"the workspace write lock could not be recorded: {error}") from None
    return descriptor


@contextlib.contextmanager
def exclusive_write(description: str) -> Iterator[None]:
    """Hold the workspace's single write slot for the duration of the block.

    Every write node mutates one shared working tree -- HEAD, the index and the
    local refs -- so two supervised runs against one workspace would interleave
    destructively: one run's restore would checkout the branch the other run
    happened to leave at HEAD, and one run's failure handler would abort the
    other run's half-applied merge. The engine's run lane does not serialize
    them (it is keyed per pipeline, so an `integrate` run and an `update` run
    each get their own), so the exclusion is pack-owned and taken here.

    The lock file is never unlinked. The exclusion is the advisory lock on the
    open descriptor, not the file's presence, so removing the path would only
    let a later writer create a second, independently-locked file at the same
    name while a holder still holds the first.

    It is deliberately held only across the write itself. The read-only nodes --
    precheck, tests, review, gate -- and the human turn an escalation waits on
    run outside it, so an outstanding escalation never holds the workspace for
    the minutes or hours a human may take to answer.
    """
    descriptor = _take_lock(git_directory() / WRITE_LOCK_NAME, description)
    try:
        yield
    finally:
        os.close(descriptor)


def read_payload() -> dict[str, Any]:
    """Return the node's resolved inputs, from the file the engine names.

    The file always holds the whole input map. Stdin does not: a node with one
    declared input receives that input's bare value there.
    """
    return json.loads(Path(os.environ["ARTALIZED_INPUT_FILE"]).read_text())


def load_plan(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the plan a downstream node was handed by the precheck node."""
    plan = payload.get("plan")
    if isinstance(plan, dict):
        return plan
    if isinstance(plan, str) and plan.strip():
        return json.loads(plan)
    raise PlanError("no resolved plan reached this node")


def plan_of(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the resolved plan for *payload*, deriving it when none was handed on.

    Only the node directly downstream of the precheck receives its plan as an
    input: the engine activates every consumer of a producer as soon as that
    producer completes, so a node that referenced the precheck's output would run
    the moment the precheck did, ahead of the review and the gate. Every later
    node therefore carries the trigger's own `branch_id` and the pipeline's
    `direction` -- pipeline-scoped references, which create no edge -- and
    re-derives the same plan from them. The derivation is a pure read of the
    repository and the pack's topology configuration, so it answers identically
    wherever in the graph it runs.
    """
    if payload.get("plan"):
        return load_plan(payload)
    return resolve_plan(
        str(payload.get("branch_id", "")).strip(),
        str(payload.get("direction", "")).strip(),
    )


def last_json_object(text: str) -> dict[str, Any] | None:
    """Return the last complete JSON object in *text*, or None when there is none.

    An agent's output channel is its transcript, so the review it reports arrives
    as the last object in whatever it said on the way there.
    """
    depth = 0
    end = -1
    for index in range(len(text) - 1, -1, -1):
        character = text[index]
        if character == "}":
            if depth == 0:
                end = index
            depth += 1
        elif character == "{":
            depth -= 1
            if depth == 0 and end != -1:
                try:
                    decoded = json.loads(text[index:end + 1])
                except json.JSONDecodeError:
                    end = -1
                    continue
                return decoded if isinstance(decoded, dict) else None
    return None


def review_of(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the review the AI node reported, from *payload*.

    The review arrives on the agent node's output channel, which carries the
    agent's own text rather than the typed values the contract declares: the
    engine writes those to the run's variable store and its own reference syntax
    would reach them, but a contract-based agent may not restate its outputs on
    the node and startup validation refuses the reference without that
    restatement. The contract therefore also requires the review as a JSON object
    in the agent's final message, which is what is read here. A payload carrying
    the keys directly is accepted too, which keeps the node drivable outside a
    run.
    """
    review = payload.get("review")
    if isinstance(review, str):
        review = last_json_object(review)
    if not isinstance(review, dict):
        review = {}
    return {
        "confidence": review.get("confidence", payload.get("confidence")),
        "summary": review.get("summary", payload.get("summary")),
    }


def configuration() -> dict[str, Any]:
    """Return the pack configuration, workspace overrides applied."""
    return branch_topology.load_configuration(workspace_root())


def resolve_plan(branch_id: str, direction: str) -> dict[str, Any]:
    """Return the operation *direction* on *branch_id* resolves to.

    Args:
        branch_id: The branch the caller named on the trigger.
        direction: Either `integrate` (the branch lands in its parent) or
            `update` (the parent's commits come into the branch).

    Returns:
        The resolved plan: the branch, its derived parent and type, the derived
        strategy, and the source, target and operation the git nodes act on.

    Raises:
        PlanError: If the direction is unknown, the branch is absent, or the
            branch has no derived parent to act against.
    """
    if direction not in (INTEGRATE, UPDATE):
        raise PlanError(f"unknown direction '{direction}'")
    if not branch_id:
        raise PlanError("no branch was named on the trigger")

    settings = configuration()
    source = branch_topology.GitSource(workspace_root())
    topology = branch_topology.resolve_branch_topology(source, settings, branch_id)
    if topology is None:
        raise PlanError(f"branch '{branch_id}' does not exist in this repository")
    if topology["parentId"] is None:
        raise PlanError(f"branch '{branch_id}' has no derived parent to act against")

    strategy = topology["strategy"] or MERGE
    if direction == INTEGRATE:
        from_branch, to_branch = topology["name"], topology["parentId"]
        operation = strategy
    else:
        from_branch, to_branch = topology["parentId"], topology["name"]
        # An update never squashes: collapsing the parent's history into the
        # branch would rewrite commits the branch shares with everything else
        # under that parent. A squash topology updates by merge.
        operation = REBASE if strategy == REBASE else MERGE

    return {
        "branchId": topology["name"],
        "branch": topology["name"],
        "parent": topology["parentId"],
        "type": topology["type"],
        "strategy": strategy,
        "direction": direction,
        "source": from_branch,
        "target": to_branch,
        "operation": operation,
    }


def approval_mode(payload: dict[str, Any]) -> str:
    """Return when the caller wants this run to ask a person.

    The caller may choose this, because the caller is also who answers: whoever
    can start a run can approve it. Failing tests and conflicts stop a run in
    every mode.
    """
    mode = str(payload.get("approval") or ASK_WHEN_UNSURE).strip()
    if mode not in (ASK_WHEN_UNSURE, ASK_ALWAYS, ASK_NEVER):
        raise PlanError(f"unknown approval mode '{mode}'")
    return mode


def directory_of(branch: str) -> Path:
    """Return the working tree to write *branch* in.

    Git allows a branch in one working tree only, so a branch that is open in a
    linked worktree is written there. Any other branch is written in the
    workspace, which checks it out for as long as that takes.
    """
    path = None
    for line in git("worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
        elif line == f"branch refs/heads/{branch}" and path is not None:
            return path
    return workspace_root()


def branch_reference(branch: str) -> str:
    """Return the full name of the local branch *branch*.

    Git resolves a short name to a tag before it resolves it to a branch, so a
    tag that shares the name of a branch would be compared, merged or published
    in its place.
    """
    return f"refs/heads/{branch}"


def written_branches(plan: dict[str, Any]) -> list[str]:
    """Return the branches that *plan* checks out, in the order it does."""
    if plan["direction"] == INTEGRATE and plan["operation"] == REBASE:
        return [str(plan["source"]), str(plan["target"])]
    return [str(plan["target"])]


def git_directory_of(directory: Path) -> Path:
    """Return the git directory of the working tree at *directory*."""
    return Path(git("rev-parse", "--absolute-git-dir", directory=directory).strip())


def _marker_is_present(directory: Path, git_directory: Path, marker: str) -> bool:
    """Return whether git keeps *marker* for the working tree at *directory*."""
    if (git_directory / marker).exists():
        return True
    if marker not in _OPERATION_REFERENCES:
        return False
    return _git(directory, "rev-parse", "--verify", "--quiet", marker).returncode == 0


def operation_in_progress(directory: Path) -> str:
    """Return the name of the git operation that is open in *directory*, or an empty string.

    A merge, a rebase, a cherry-pick, a revert, a patch series and a bisect each
    belong to whoever started them. A run that switched the branch under one, or
    that cleaned up after itself in the same working tree, would end it or leave
    it pointing at the wrong branch.
    """
    git_directory = git_directory_of(directory)
    names = [
        name
        for marker, name in _OPERATION_MARKERS
        if _marker_is_present(directory, git_directory, marker)
    ]
    return names[0] if names else ""


def _working_trees() -> list[Path]:
    """Return every working tree of the repository that is present on disk."""
    listed = [
        Path(line.removeprefix("worktree "))
        for line in git("worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]
    return [directory for directory in listed if directory.is_dir()]


def _operation_holding(branch: str, directory: Path) -> str:
    """Return the operation in *directory* that took HEAD off *branch*, or an empty string.

    A rebase and a bisect detach HEAD, so git no longer lists the branch as
    checked out there, but it still refuses to check it out anywhere else.

    A working tree whose git directory cannot be read holds nothing that can be
    looked up; git itself still guards the branches it knows to be in use there.
    """
    found = _git(directory, "rev-parse", "--absolute-git-dir")
    if found.returncode != 0:
        return ""
    git_directory = Path(found.stdout.strip())
    names = []
    for record, name in _DETACHING_OPERATIONS:
        path = git_directory / record
        if path.is_file() and path.read_text().strip().removeprefix("refs/heads/") == branch:
            names.append(name)
    return names[0] if names else ""


def require_no_operation(branch: str, directory: Path) -> None:
    """Refuse to write *branch* in *directory* while a git operation is open in the way.

    Any operation that is open in *directory* counts, whatever branch it is on:
    the write checks *branch* out there. A rebase or a bisect of *branch* counts
    in every working tree.
    """
    operation = operation_in_progress(directory)
    if operation:
        raise PlanError(
            f"a {operation} is in progress in {directory}, and '{branch}' has to be written "
            "there. Finish or abort it, then run again. Nothing was changed"
        )
    for working_tree in _working_trees():
        operation = _operation_holding(branch, working_tree)
        if operation:
            raise PlanError(
                f"a {operation} of '{branch}' is in progress in {working_tree}. "
                "Finish or abort it, then run again. Nothing was changed"
            )


def _listed(*arguments: str, directory: Path | None = None) -> set[str]:
    """Return the entries that one git command prints with `-z`.

    A file name is any string of bytes. It is decoded the way Python decodes the
    names on disk, so that a name that is not valid UTF-8 still names its file.
    """
    completed = subprocess.run(
        ["git", "-C", str(directory or workspace_root()), *arguments],
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        refusal = os.fsdecode(completed.stderr).strip()
        raise PlanError(f"git {' '.join(arguments)} failed: {refusal}")
    return {os.fsdecode(entry) for entry in completed.stdout.split(b"\0") if entry}


def _tree_paths(tree: str, directory: Path | None = None) -> tuple[set[str], set[str]]:
    """Return the paths of the files in *tree* and, apart from them, of its submodules."""
    files: set[str] = set()
    submodules: set[str] = set()
    for entry in _listed("ls-tree", "-r", "-z", "--full-tree", tree, directory=directory):
        head, path = entry.split("\t", 1)
        (submodules if head.split()[1] == "commit" else files).add(path)
    return files, submodules


def merged_tree(target: str, source: str) -> str:
    """Return the tree that merging *source* into *target* gives, or an empty string.

    Empty means that git cannot compute it: the two conflict, or this git is too
    old.
    """
    merged = _git(workspace_root(), "merge-tree", "--write-tree", target, source)
    return merged.stdout.split()[0] if merged.returncode == 0 else ""


def _paths_the_run_brings(plan: dict[str, Any], top: Path) -> tuple[set[str], set[str]]:
    """Return every path that the run writes a file at, and apart from those its submodules.

    A merge or a squash writes the target and what merging the source into it
    gives, so a file that the target stopped tracking is not written although the
    source still has it. The source counts as a whole for a rebase, which checks
    it out, and when git cannot compute the merge.

    A rebase checks out each commit that it replays, so a file that one of them
    adds and a later one removes is written too. Every path is relative to *top*,
    the top of the checkout.
    """
    source = branch_reference(str(plan["source"]))
    target = branch_reference(str(plan["target"]))
    merged = merged_tree(target, source)
    trees = [target, merged] if merged else [target]
    if not merged or plan["operation"] == REBASE:
        trees.append(source)
    files: set[str] = set()
    submodules: set[str] = set()
    for tree in trees:
        tree_files, tree_submodules = _tree_paths(tree)
        files |= tree_files
        submodules |= tree_submodules
    if plan["operation"] == REBASE:
        onto, replayed = (source, target) if plan["direction"] == UPDATE else (target, source)
        files |= _paths_of_replayed_commits(onto, replayed, top)
    return files, submodules


def _paths_of_replayed_commits(onto: str, replayed: str, top: Path) -> set[str]:
    """Return every path that a commit of *replayed* that *onto* does not have touches."""
    return _listed(
        # With `log.showSignature`, git would print the check of a signature
        # in front of a path.
        "log", "--no-show-signature", "--format=", "--name-only", "--no-renames",
        "--ignore-submodules=all", "-z", f"{onto}..{replayed}",
        directory=top,
    )


def _occupied(directory: Path, path: str) -> str:
    """Return the part of *path* that is on disk in *directory*, or an empty string.

    Git writes a file only after it has removed what is in its place: a file or
    a link where one of the folders of *path* has to be, or whatever is at *path*
    itself.
    """
    parts = Path(path).parts
    for count in range(1, len(parts) + 1):
        candidate = Path(*parts[:count])
        # `os.lstat` and not `Path.is_file`, which in some Python versions
        # answers False for a folder that may not be looked into.
        try:
            mode = os.lstat(directory / candidate).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return ""
        if stat.S_ISLNK(mode) or stat.S_ISREG(mode):
            return candidate.as_posix()
    return path


def _is_folder(found: Path) -> bool:
    """Return whether *found* is a folder itself, and not a link to one."""
    return found.is_dir() and not found.is_symlink()


def _tracked_as(directory: Path, place: str, spellings: dict[str, str]) -> bool:
    """Return whether *place* is a tracked file that the index spells with other letters.

    A file system that does not tell upper case from lower case answers for both
    spellings with the one file.
    """
    twin = spellings.get(place.casefold())
    if twin is None or not os.path.lexists(directory / twin):
        return False
    return os.path.samestat(os.lstat(directory / place), os.lstat(directory / twin))


def _entries_below(directory: Path, folder: str) -> set[str]:
    """Return every file and link in *folder*, and every repository as one entry that ends in `/`.

    Links are not followed and a repository is not read through. The folder is
    read here, because git lists nothing below a folder that is inside another
    repository.
    """
    if os.path.lexists(directory / folder / ".git"):
        return {f"{folder}/"}
    found: set[str] = set()
    for parent, folders, files in os.walk(directory / folder):
        below = Path(parent).relative_to(directory)
        links = [name for name in folders if os.path.islink(os.path.join(parent, name))]
        repositories = [
            name
            for name in folders
            if name not in links and os.path.lexists(os.path.join(parent, name, ".git"))
        ]
        folders[:] = [name for name in folders if name not in links + repositories]
        found |= {(below / name).as_posix() for name in files + links}
        found |= {f"{(below / name).as_posix()}/" for name in repositories}
    return found


def _submodules_of(directory: Path) -> list[str]:
    """Return the paths of the submodules in the index of the checkout at *directory*."""
    entries = (
        entry.split("\t", 1)
        for entry in _listed("ls-files", "--stage", "-z", directory=directory)
    )
    return [path for head, path in entries if head.startswith("160000 ")]


def _submodules_replaced(directory: Path, paths: set[str]) -> list[str]:
    """Return the submodules in the index of *directory* that a file of *paths* takes the place of.

    A file takes it when it is at the path of the submodule or of a folder above it.
    """
    return [
        path
        for path in _submodules_of(directory)
        if path in paths or any(parent.as_posix() in paths for parent in Path(path).parents)
    ]


def _own_in_submodule(directory: Path, submodule: str) -> set[str]:
    """Return what only the folder of *submodule* holds, and would be deleted with it.

    A `.git` folder in it is the only copy of its repository. A `.git` file points
    to a repository that is kept elsewhere, so only the files that it does not
    track are lost. A submodule that was never filled has no `.git`, and git run
    there would answer for the outer repository.

    Git lists nothing below a submodule of the submodule, so each of those is
    looked into in the same way.
    """
    repository = directory / submodule / ".git"
    if repository.is_dir():
        return {f"{submodule}/"}
    if not repository.is_file():
        return _entries_below(directory, submodule) if _is_folder(directory / submodule) else set()
    own = {
        f"{submodule}/{path}"
        for path in _listed("ls-files", "--others", "-z", directory=directory / submodule)
    }
    for inner in _submodules_of(directory / submodule):
        own |= _own_in_submodule(directory, f"{submodule}/{inner}")
    return own


def files_in_the_way(directory: Path, paths: set[str], submodules: set[str]) -> list[str]:
    """Return the files in *directory* that git does not track there and that are at one of *paths*.

    *directory* is the top of a checkout and *paths* are relative to it, because
    a switch or a merge writes the whole checkout wherever it is started.

    Git overwrites such a file without asking when it is ignored, and deletes it
    when the checkout moves on. Only the places of *paths* that the index of
    *directory* does not hold are looked at, so the cost follows the number of
    tracked files; an ignored folder is read only when it is at the very place of
    one of *paths*. A folder at the path of one of *submodules* stays as it is, so
    only a file or a link is in the way of a submodule.

    Git also removes the folder of a submodule in the index, without asking, when
    it switches to a file in its place; what only that folder holds is in the way.
    """
    tracked = _listed("ls-files", "-z", directory=directory)
    places = {_occupied(directory, path) for path in paths - tracked}
    places |= {
        place
        for place in (_occupied(directory, path) for path in submodules - tracked)
        if not _is_folder(directory / place)
    }
    places -= tracked | {""}
    folders = sorted(place for place in places if _is_folder(directory / place))
    entries = places.difference(folders)
    for folder in folders:
        entries |= _entries_below(directory, folder)
    spellings = {path.casefold(): path for path in tracked}
    found = {
        entry
        for entry in entries
        if entry.removesuffix("/") not in tracked
        and not _tracked_as(directory, entry.removesuffix("/"), spellings)
    }
    for submodule in _submodules_replaced(directory, paths):
        found |= _own_in_submodule(directory, submodule)
    return sorted(found)


def require_nothing_in_the_way(plan: dict[str, Any], directory: Path) -> None:
    """Refuse *plan* when writing in *directory* would overwrite a file git does not track there."""
    top = Path(git("rev-parse", "--show-toplevel", directory=directory).rstrip("\n"))
    _refuse_files_in_the_way(top, *_paths_the_run_brings(plan, top))


def require_nothing_in_the_way_of_rebase(directory: Path, onto: str, branch: str) -> None:
    """Refuse when rebasing *branch* onto *onto* in *directory* would overwrite such a file.

    Both are given as git resolves them, a full reference or a commit. The rebase
    checks out *onto* and then each commit of *branch* that it replays, and the
    run has *branch* itself checked out before and after. A branch that is on top
    of *onto* with no merge commit in between is up to date: git writes nothing
    then, and only *branch* is checked out.
    """
    top = Path(git("rev-parse", "--show-toplevel", directory=directory).rstrip("\n"))
    files: set[str] = set()
    submodules: set[str] = set()
    up_to_date = _is_up_to_date(onto, branch, top)
    trees = (branch,) if up_to_date else (onto, branch, merged_tree(onto, branch))
    for tree in filter(None, trees):
        tree_files, tree_submodules = _tree_paths(tree)
        files |= tree_files
        submodules |= tree_submodules
    if not up_to_date:
        files |= _paths_of_replayed_commits(onto, branch, top)
    _refuse_files_in_the_way(top, files, submodules)


def _is_up_to_date(onto: str, branch: str, top: Path) -> bool:
    """Say whether rebasing *branch* onto *onto* leaves every commit as it is."""
    on_top = git_status("merge-base", "--is-ancestor", onto, branch, directory=top)
    merges = git_status("rev-list", "--merges", "--max-count=1", f"{onto}..{branch}", directory=top)
    return on_top.returncode == 0 and merges.returncode == 0 and not merges.stdout


def require_nothing_in_the_way_of(trees: list[str], directory: Path) -> None:
    """Refuse to write one of *trees* into *directory* over a file git does not track there.

    For a run that writes no land or update plan: it names the commits or trees
    whose files it puts into the checkout.
    """
    top = Path(git("rev-parse", "--show-toplevel", directory=directory).rstrip("\n"))
    files: set[str] = set()
    submodules: set[str] = set()
    for tree in trees:
        tree_files, tree_submodules = _tree_paths(tree)
        files |= tree_files
        submodules |= tree_submodules
    _refuse_files_in_the_way(top, files, submodules)


def require_nothing_in_the_way_of_switch(ref: str, directory: Path) -> None:
    """Refuse to switch the checkout at *directory* to *ref* over a file git does not track.

    A switch writes only what differs between `HEAD` and *ref*, so a file that
    is the same in both stays as it is, also one that the index no longer holds.
    Without a commit at `HEAD` it writes every file.
    """
    top = Path(git("rev-parse", "--show-toplevel", directory=directory).rstrip("\n"))
    files, submodules = _tree_paths(ref)
    if git_status("rev-parse", "--verify", "--quiet", "HEAD", directory=top).returncode == 0:
        differing = _differing_paths(top, "HEAD", ref)
        files &= differing
        submodules &= differing
    _refuse_files_in_the_way(top, files, submodules)


def _differing_paths(top: Path, old: str, new: str) -> set[str]:
    """Return the paths that differ between two commits of the checkout at *top*."""
    return _listed(
        # A setting of the user's can hide a submodule from `git diff`.
        "diff", "--name-only", "--no-renames", "--ignore-submodules=none", "-z", old, new,
        directory=top,
    )


def require_no_work_in_submodules_that_move(ref: str, directory: Path) -> None:
    """Refuse to switch the checkout at *directory* to *ref* when git would discard work in a submodule.

    With `submodule.recurse` set, a switch also moves each submodule whose
    commit differs between `HEAD` and *ref*, and with it every submodule inside
    that one. Git does not look first: it drops uncommitted changes there,
    leaves a commit that the branch does not record, and overwrites a file that
    the submodule does not track. Without the setting a switch leaves every
    submodule as it is.
    """
    top = Path(git("rev-parse", "--show-toplevel", directory=directory).rstrip("\n"))
    recurses = git_status("config", "--type=bool", "--get", "submodule.recurse", directory=top)
    has_commit = git_status("rev-parse", "--verify", "--quiet", "HEAD", directory=top)
    if recurses.stdout.strip() != "true":
        return
    # Without a commit at `HEAD`, every submodule of *ref* is new to the checkout.
    old = "HEAD" if has_commit.returncode == 0 else None
    found = _work_in_moved_submodules(top, old, ref)
    if not found:
        return
    named = ", ".join(found[:_NAMED_FILES_IN_THE_WAY])
    if len(found) > _NAMED_FILES_IN_THE_WAY:
        named += f" and {len(found) - _NAMED_FILES_IN_THE_WAY} more"
    raise PlanError(
        f"{top} has `submodule.recurse` set, so the switch would also move its submodules, and "
        f"git would discard this there without asking: {named}. {_advice_for(found)}, then run "
        "again. Nothing was changed"
    )


def _advice_for(found: list[str]) -> str:
    """Say what to do about the work in *found*.

    A commit of a submodule that the branch has only needs to be recorded. A
    submodule that only the branch of the run records has to be at its commit.
    """
    if any("the branch you switch to records" in entry for entry in found):
        return (
            "In that submodule, keep your work on a branch, move the named files out, and check "
            "out the commit named above"
        )
    committed = sum(entry.endswith("than the branch you are on records)") for entry in found)
    if committed == len(found):
        return "Record it in the branch you are on"
    if committed:
        return (
            "Record a commit of a submodule in the branch you are on, commit other work, or move "
            "the files out of the submodule"
        )
    return "Commit that work, or move the files out of the submodule"


def _recorded_submodules(checkout: Path, commit: str) -> dict[str, str]:
    """Return the commit that *commit* records for each submodule, by its path."""
    recorded: dict[str, str] = {}
    for entry in _listed("ls-tree", "-r", "-z", "--full-tree", commit, directory=checkout):
        head, path = entry.split("\t", 1)
        if head.split()[1] == "commit":
            recorded[path] = head.split()[2]
    return recorded


def _work_in_moved_submodules(
    checkout: Path, old: str | None, new: str | None, *, inside_moved: bool = False
) -> list[str]:
    """Return what a switch of *checkout* from *old* to *new* discards in its submodules.

    At the top, git moves a submodule whose commit differs between the two, also
    one that only *new* records. Inside a moved submodule (*inside_moved*) it
    resets every one, also one whose commit stays. *old* is None when *checkout*
    has no commit, and *new* is None when it is removed. Paths are relative to
    *checkout*.
    """
    records = _recorded_submodules(checkout, old) if old else {}
    moves_to = _recorded_submodules(checkout, new) if new else {}
    found: list[str] = []
    for path in sorted(records.keys() | moves_to.keys()):
        recorded, target = records.get(path), moves_to.get(path)
        if not inside_moved and recorded == target:
            continue
        if not _is_moved_by_git(checkout, path, new if target else old, new):
            continue
        folder = checkout / path
        if (folder / ".git").exists():
            entries = _work_in_submodule(folder, recorded, target)
        elif target and _is_folder(folder):
            entries = _files_in_unpopulated_submodule(checkout, path, new, target)
        else:
            entries = []
        found += [f"{path}{entry}" for entry in entries]
    return found


def _is_moved_by_git(checkout: Path, path: str, commit: str, new: str | None) -> bool:
    """Say whether git touches the submodule at *path* when it switches *checkout* to *new*.

    Git leaves one alone that has no entry in `.gitmodules` or that is not
    active. `submodule.<name>.active` decides that, else the paths that
    `submodule.active` names, else whether `submodule.<name>.url` is set.
    *commit* is one that records the submodule.
    """
    name = _submodule_name(checkout, path, new)
    if name is None:
        return False
    flag = git_status(
        "config", "--type=bool", "--get", f"submodule.{name}.active", directory=checkout
    )
    if flag.returncode == 0:
        return flag.stdout.strip() == "true"
    listed = git_status("config", "--null", "--get-all", "submodule.active", directory=checkout)
    patterns = [pattern for pattern in listed.stdout.split("\0") if pattern]
    if patterns:
        return path in _paths_matching(checkout, commit, patterns)
    url = git_status("config", "--get", f"submodule.{name}.url", directory=checkout)
    return url.returncode == 0


def _paths_matching(checkout: Path, commit: str, patterns: list[str]) -> set[str]:
    """Return the paths of *commit* that match the pathspecs *patterns*, as git reads them."""
    empty_tree = git("hash-object", "-t", "tree", os.devnull, directory=checkout).strip()
    return _listed(
        "diff-tree", "-r", "--name-only", "--ignore-submodules=none", "-z", empty_tree, commit,
        "--", *patterns,
        directory=checkout,
    )


def _work_in_submodule(folder: Path, recorded: str | None, moves_to: str | None) -> list[str]:
    """Return what moving the submodule at *folder* from *recorded* to *moves_to* discards.

    Each entry continues the path of the submodule: a reason in brackets, or a
    slash and a file or a submodule inside it. *recorded* is None when the
    branch that is left does not record the submodule. *moves_to* is None when
    the submodule is removed; git then keeps the files that it does not track.
    """
    head = git_status("rev-parse", "--verify", "--quiet", "HEAD", directory=folder).stdout.strip()
    # One that is already where it moves to stays there.
    elsewhere = head not in (recorded or moves_to, moves_to)
    if elsewhere and recorded:
        return [" (is at another commit than the branch you are on records)"]
    # Git refuses the switch itself when the submodule does not have the commit.
    known = moves_to is None or git_status(
        "cat-file", "-e", f"{moves_to}^{{commit}}", directory=folder
    ).returncode == 0
    found = []
    if elsewhere:
        found.append(
            f" (is at another commit than {moves_to[:12]}, which the branch you switch to records)"
        )
    if _has_changes_of_its_own(folder):
        found.append(
            " (has uncommitted changes)" if recorded
            else f" (has uncommitted changes; the branch you switch to records {moves_to[:12]})"
        )
    if not known:
        return found
    # All of it is named at once where the user has to check out another commit.
    if moves_to is not None and (elsewhere or not found):
        files, submodules = _tree_paths(moves_to, folder)
        differing = _differing_paths(folder, head, moves_to)
        in_the_way = files_in_the_way(folder, files & differing, submodules & differing)
        found += [f"/{entry}" for entry in in_the_way]
    if elsewhere:
        return found
    inner = _work_in_moved_submodules(folder, head, moves_to, inside_moved=True)
    return found + [f"/{entry}" for entry in inner]


def _files_in_unpopulated_submodule(checkout: Path, path: str, ref: str, commit: str) -> list[str]:
    """Return the files that git overwrites when it fills the folder of a submodule.

    The folder at *path* holds no repository. Git writes every file of *commit*,
    which *ref* records there, into it. When the commit cannot be read, every
    file in the folder counts. Each entry continues the path of the submodule.
    """
    folder = checkout / path
    repository = _module_repository(checkout, path, ref)
    readable = repository is not None and git_status(
        "cat-file", "-e", f"{commit}^{{commit}}", directory=repository
    ).returncode == 0
    if not readable:
        return sorted(entry.removeprefix(path) for entry in _entries_below(checkout, path))
    files, submodules = _tree_paths(commit, repository)
    in_the_way = {_occupied(folder, file) for file in files}
    # A folder is where a submodule inside this one belongs.
    in_the_way |= {
        place
        for place in (_occupied(folder, submodule) for submodule in submodules)
        if place and not _is_folder(folder / place)
    }
    return sorted(f"/{place}" for place in in_the_way if place)


def _module_repository(checkout: Path, path: str, ref: str) -> Path | None:
    """Return where git keeps the repository of the submodule at *path*, or None.

    The name of the submodule is read from `.gitmodules` of the checkout, then
    from the one that *ref* holds.
    """
    name = _submodule_name(checkout, path, ref)
    if name is None:
        return None
    git_directory = git("rev-parse", "--absolute-git-dir", directory=checkout).rstrip("\n")
    repository = Path(git_directory) / "modules" / name
    return repository if repository.is_dir() else None


def _submodule_name(checkout: Path, path: str, ref: str | None) -> str | None:
    """Return the name that `.gitmodules` gives the submodule at *path*, or None."""
    sources = [["--file", ".gitmodules"]]
    if ref:
        sources.append(["--blob", f"{ref}:.gitmodules"])
    for source in sources:
        listed = git_status(
            "config", *source, "--null", "--get-regexp", r"^submodule\..*\.path$",
            directory=checkout,
        )
        for entry in listed.stdout.split("\0"):
            key, _, value = entry.partition("\n")
            if value == path:
                return key.removeprefix("submodule.").removesuffix(".path")
    return None


def _has_changes_of_its_own(folder: Path) -> bool:
    """Say whether *folder* has uncommitted changes, apart from work inside its submodules.

    A submodule that is staged at another commit counts. Work that is only
    inside a submodule is looked up there, by its own name.
    """
    staged = git("diff", "--cached", "--name-only", "--ignore-submodules=none", directory=folder)
    unstaged = git("diff", "--name-only", "--ignore-submodules=all", directory=folder)
    return bool(staged.strip() or unstaged.strip())


def _refuse_files_in_the_way(top: Path, paths: set[str], submodules: set[str]) -> None:
    """Raise with the files in the checkout at *top* that are in the way of *paths*."""
    try:
        files = files_in_the_way(top, paths, submodules)
    except OSError as error:
        folder = Path(error.filename).parent if error.filename else top
        raise PlanError(
            f"{folder} cannot be looked into ({error.strerror}), so the run cannot tell whether "
            "it would overwrite a file there. Give yourself access to it, then run again. "
            "Nothing was changed"
        ) from error
    if not files:
        return
    named = ", ".join(files[:_NAMED_FILES_IN_THE_WAY])
    if len(files) > _NAMED_FILES_IN_THE_WAY:
        named += f" and {len(files) - _NAMED_FILES_IN_THE_WAY} more"
    raise PlanError(
        f"{top} holds files that git does not track there, and the run would overwrite "
        f"or delete them, because the run writes a file in the same place: {named}. Move them "
        "out of that directory, then run again. Nothing was changed"
    )


def require_writable(plan: dict[str, Any]) -> None:
    """Refuse *plan* when it could not be written, before anyone is asked about it.

    Untracked files are not uncommitted changes: an Artalized workspace always
    carries its own `.artalized/` directory, which the repository does not track.
    A merge or a rebase touches a path git is not following only when it writes
    a file there, and only such a file refuses the write.

    An operation that is open where the write happens refuses it first: its
    message says what to finish, where the one about uncommitted changes would
    tell the user to stash the half of a merge.
    """
    for branch in written_branches(plan):
        directory = directory_of(branch)
        if not os.access(directory, os.W_OK):
            raise PlanError(
                f"'{branch}' is open in the worktree {directory}, which this run cannot "
                "write to. Switch that worktree to another branch, or run "
                "'git worktree prune' if it no longer exists"
            )
        require_no_operation(branch, directory)
        if git("status", "--porcelain", "--untracked-files=no", directory=directory).strip():
            raise PlanError(
                f"{directory} has uncommitted changes, and '{branch}' has to be written "
                "there. Commit or stash them first"
            )
        require_nothing_in_the_way(plan, directory)


def require_no_conflict(plan: dict[str, Any]) -> None:
    """Refuse *plan* when the two branches conflict, writing nothing.

    No approval resolves a conflict, so nobody is asked about one.
    """
    files = _conflicting_files(plan)
    if files is None:
        return
    named = ", ".join(files[:_NAMED_CONFLICTS])
    if len(files) > _NAMED_CONFLICTS:
        named += f" and {len(files) - _NAMED_CONFLICTS} more"
    raise PlanError(
        f"{plan['source']} and {plan['target']} conflict"
        f"{f' in {named}' if named else ''}. Nothing was changed. "
        f"Merge {plan['source']} into {plan['target']} by hand to resolve it"
    )


def _conflicting_files(plan: dict[str, Any]) -> list[str] | None:
    """Return the files in conflict, as far as git names them, or None without one.

    The check merges the two trees in memory. `git merge-tree --write-tree`
    answers by exit status on any git that knows it; an older git answers by
    printing conflict markers into its diff, which is what the fallback reads.
    """
    repository = workspace_root()
    target = branch_reference(str(plan["target"]))
    source = branch_reference(str(plan["source"]))
    probe = _git(
        repository,
        "merge-tree", "--write-tree", "--name-only", "--no-messages",
        target, source,
    )
    if probe.returncode == 0:
        return None
    if probe.returncode == _MERGE_TREE_CONFLICT_RETURNCODE:
        # The first line is the merged tree.
        return probe.stdout.splitlines()[1:]
    if probe.returncode != _MERGE_TREE_USAGE_RETURNCODE:
        raise PlanError(f"conflict check failed: {probe.stderr.strip()}")

    base = _git(repository, "merge-base", target, source)
    if base.returncode != 0:
        raise PlanError(f"conflict check failed: {base.stderr.strip()}")
    legacy = _git(repository, "merge-tree", base.stdout.strip(), target, source)
    if legacy.returncode != 0:
        raise PlanError(f"conflict check failed: {legacy.stderr.strip()}")
    return [] if "<<<<<<<" in legacy.stdout else None


def describe(plan: dict[str, Any]) -> str:
    """Return the one-line human description of *plan*."""
    return (
        f"{plan['direction']} {plan['source']} -> {plan['target']} "
        f"as {plan['operation']}"
    )


def git(*arguments: str, directory: Path | None = None) -> str:
    """Run one git command, in the workspace by default, raising on a non-zero exit."""
    completed = _git(directory or workspace_root(), *arguments)
    if completed.returncode != 0:
        raise PlanError(f"git {' '.join(arguments)} failed: {completed.stderr.strip()}")
    return completed.stdout


def git_status(
    *arguments: str, directory: Path | None = None
) -> subprocess.CompletedProcess:
    """Run one git command, in the workspace by default, and return the whole result."""
    return _git(directory or workspace_root(), *arguments)


def _git(repository: Path, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        capture_output=True,
        text=True,
        # A diff can hold bytes that are not UTF-8.
        errors="replace",
        check=False,
    )


def fail(message: str) -> None:
    """Report *message* on stderr and end the node as failed."""
    print(message, file=sys.stderr)
    sys.exit(1)
