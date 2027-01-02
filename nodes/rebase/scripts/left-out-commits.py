#!/usr/bin/env python3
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

"""Say which commits of a branch are not on its rebased copy, and whether that is safe.

A rebase leaves a commit out when the target already holds its change, and an
agent can squash commits together. An agent that resolves conflicts can also
leave one out by skipping it, and the branch then loses that work without a
word. Nothing here reads a change to judge it. Nothing of a commit that is left
out is missing only when git can show it:

- the target or the copy has a commit with the same patch, or
- every file that the commit touched is, on the rebased copy, exactly what
  merging the branch into the target gives, that merge has no conflict in it,
  and the target did not move it. A file that the branch renamed in a later
  commit must pass this under its new name too. No change of the branch to such
  a file is missing from the copy.

The copy is also looked at for commits that are not on top of the target: a
copy that was merged with the target keeps the old commits below the merge.

Usage: left-out-commits.py <target commit> <branch commit> <copy commit>
<target now>, run in the repository. The first is the commit of the target that
the run started from, the last is the target as it is now. Prints one line per
finding, `<kind><TAB><short commit> <subject>`, where the kind is:

- `not-on-target`: a commit of the copy that is not on top of the target
- `missing`: a commit of the branch that is not on the copy, and git cannot
  show that none of its change is missing there
- `nothing-missing`: a commit of the branch that is not on the copy, and git
  shows that none of its change is missing there
"""

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import pipeline_ops

_MERGE_TREE_CONFLICT_RETURNCODE = 1

_FIELD = "\x1f"
_RECORD = "\x1e"
# The commit, its short name, then what a rebase keeps of a commit when it
# writes it again: the author, the author's date and the subject.
_FORMAT = _FIELD.join(("%H", "%h", "%an", "%ae", "%at", "%s")) + _RECORD


class Commit:
    """One commit: its name, how to show it, and what a rebase keeps of it."""

    def __init__(self, record: str) -> None:
        name, short, *kept = record.split(_FIELD)
        self.name = name
        self.shown = f"{short} {kept[-1]}"
        self.kept = tuple(kept)


def _commits(*revisions: str, merges: bool = False) -> list[Commit]:
    """Return the commits that *revisions* select, oldest first, without merges unless asked."""
    listed = pipeline_ops.git(
        # With `log.showSignature`, git would print the check of a signature.
        "log",
        "--no-show-signature",
        "--reverse",
        f"--format={_FORMAT}",
        *([] if merges else ["--no-merges"]),
        *revisions,
        "--",
    )
    return [Commit(record.strip("\n")) for record in listed.split(_RECORD) if record.strip("\n")]


def _is_ancestor(ancestor: str, commit: str) -> bool:
    answer = pipeline_ops.git_status("merge-base", "--is-ancestor", ancestor, commit)
    return answer.returncode == 0


def _base_of_copy(target_start: str, copy: str, target_now: str) -> str:
    """Return the newest commit of the target that *copy* is on top of.

    That is the target as the run found it, or a later commit of it when the
    target got commits during the run and the rebase went onto those.
    """
    shared = pipeline_ops.git_status("merge-base", copy, target_now).stdout.strip()
    return shared if shared and _is_ancestor(target_start, shared) else target_start


def _not_on_target(base: str, copy: str) -> list[Commit]:
    """Return the commits of *copy* above *base* that are not descendants of *base*."""
    on_top = {commit.name for commit in _commits("--ancestry-path", f"{base}..{copy}", merges=True)}
    return [
        commit for commit in _commits(f"{base}..{copy}", merges=True) if commit.name not in on_top
    ]


def _left_out(base: str, branch: str, copy: str) -> list[Commit]:
    """Return the commits of *branch* above *base* that *copy* does not hold again.

    A commit is held again when the copy has one with the same author, date and
    subject; the patch cannot say it, because resolving a conflict changes it.
    """
    rebased = Counter(commit.kept for commit in _commits(f"{base}..{copy}"))
    left_out = []
    for commit in _commits(f"{base}..{branch}"):
        if rebased[commit.kept] > 0:
            rebased[commit.kept] -= 1
        else:
            left_out.append(commit)
    return left_out


def _with_the_same_patch_in(copy: str, branch: str) -> set[str]:
    """Return the commits of *branch* whose patch a commit in the history of *copy* also has."""
    marked = pipeline_ops.git("cherry", copy, branch).splitlines()
    return {line[2:] for line in marked if line.startswith("- ")}


def _entries(output: str) -> set[str]:
    """Return the entries of what git printed with `-z`."""
    return {entry for entry in output.split("\0") if entry}


def _files_by_commit(base: str, branch: str) -> dict[str, set[str]]:
    """Return the files that each commit of *branch* above *base* touches, merges left out."""
    printed = pipeline_ops.git(
        "log",
        "--no-show-signature",
        "--no-merges",
        "--root",
        "--no-renames",
        "--no-relative",
        "--ignore-submodules=none",
        "--name-only",
        "-z",
        # The empty entry in front tells a commit from a file.
        "--format=%x00%H",
        f"{base}..{branch}",
        "--",
    )
    files: dict[str, set[str]] = {}
    commit = ""
    entries = iter(printed.split("\0"))
    for entry in entries:
        if not entry:
            commit = next(entries, "")
            files[commit] = set()
        else:
            # Git puts a line break between a commit and its first file.
            files[commit].add(entry.removeprefix("\n"))
    return files


def _renames(base: str, branch: str) -> list[tuple[str, str]]:
    """Return the (old, new) names of every rename in a commit of *branch* above *base*."""
    printed = pipeline_ops.git(
        "log",
        "--no-show-signature",
        "--no-merges",
        "--no-relative",
        "--find-renames",
        # No limit on the number of files in which git looks for renames.
        "-l0",
        "--diff-filter=R",
        "--name-status",
        "-z",
        "--format=",
        f"{base}..{branch}",
        "--",
    )
    entries = [entry for entry in printed.split("\0") if entry.strip()]
    # Each rename is its score, the old name and the new name.
    return list(zip(entries[1::3], entries[2::3]))


def _files_of_tree(tree: str) -> set[str]:
    return _entries(pipeline_ops.git("ls-tree", "-r", "--name-only", "--full-tree", "-z", tree))


def _files_not_as_merged(base: str, branch: str, copy: str, touched: set[str]) -> set[str] | None:
    """Return the files that do not show that the changes of *branch* are all on *copy*.

    Those are the files in which *copy* differs from what merging *branch* into
    *base* gives, the files in which that merge has a conflict, and the files
    that moved: one of *touched* that the branch has and the merge does not,
    because the target moved it, and one that the branch renamed to a file of
    this set. None when this git cannot compute the merge.
    """
    merged = pipeline_ops.git_status(
        "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", base, branch
    )
    if merged.returncode not in (0, _MERGE_TREE_CONFLICT_RETURNCODE):
        return None
    tree, *in_conflict = [entry for entry in merged.stdout.split("\0") if entry]
    differing = _entries(
        pipeline_ops.git(
            "diff", "--name-only", "--no-renames", "-z", tree, f"{copy}^{{tree}}", "--"
        )
    )
    moved_by_the_target = (touched & _files_of_tree(branch)) - _files_of_tree(tree)
    not_as_merged = {*in_conflict, *differing, *moved_by_the_target}
    renames = _renames(base, branch)
    while earlier := {old for old, new in renames if new in not_as_merged} - not_as_merged:
        not_as_merged |= earlier
    return not_as_merged


def findings(target_start: str, branch: str, copy: str, target_now: str) -> list[str]:
    """Return the lines that this script prints; the module text names the kinds."""
    base = _base_of_copy(target_start, copy, target_now)
    lines = [f"not-on-target\t{commit.shown}" for commit in _not_on_target(base, copy)]
    left_out = _left_out(base, branch, copy)
    if left_out:
        same_patch = _with_the_same_patch_in(copy, branch)
        files = _files_by_commit(base, branch)
        not_as_merged = _files_not_as_merged(base, branch, copy, set().union(*files.values()))
        for commit in left_out:
            shown = commit.name in same_patch or (
                not_as_merged is not None and not files[commit.name] & not_as_merged
            )
            lines.append(f"{'nothing-missing' if shown else 'missing'}\t{commit.shown}")
    return lines


def main() -> None:
    try:
        lines = findings(*sys.argv[1:])
    except pipeline_ops.PlanError as error:
        pipeline_ops.fail(f"{error}.")
    for line in lines:
        print(line)


if __name__ == "__main__":
    main()
