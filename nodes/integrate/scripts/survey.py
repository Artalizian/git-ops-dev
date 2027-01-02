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

"""Trial-merge every branch with the target and with each other, and fix the order.

Nothing is merged and no working tree is touched.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import branch_topology
import integration
import pipeline_ops

_TRUE = ("true", "1", "yes")


def _local_branch(name: str) -> str:
    """Return the local branch that *name* means, or *name* itself when no local branch has it.

    A caller that lists branches with git's short names gives `heads/<name>` for a
    branch that shares its name with a tag.
    """
    source = branch_topology.GitSource(pipeline_ops.workspace_root())
    return branch_topology.local_branch_name(source, name) or name


def _names(raw: Any) -> list[str]:
    if isinstance(raw, list):
        raw = " ".join(str(item) for item in raw)
    names = [_local_branch(name) for name in re.split(r"[\s,\[\]\"']+", str(raw or "")) if name]
    if not names:
        raise pipeline_ops.PlanError("no branch was named in 'branches'")
    return list(dict.fromkeys(names))


def _commit_of(name: str) -> str:
    """Return the commit that *name* means: its local branch first, as git reads a tag first."""
    reference = pipeline_ops.branch_reference(name)
    is_branch = pipeline_ops.git_status("show-ref", "--verify", "--quiet", reference).returncode == 0
    return integration.resolve_commit(reference if is_branch else name)


def _tree_of_merging(target_sha: str, sha: str) -> str:
    """Return the tree that merging *sha* into *target_sha* writes, or *sha* when git cannot merge.

    For a merge with conflicts git writes a tree too, with the exit status 1. Its
    files are what the resolved merge can write, unlike every file of the branch.
    """
    merged = pipeline_ops.git_status("merge-tree", "--write-tree", target_sha, sha)
    return merged.stdout.split()[0] if merged.returncode in (0, 1) else sha


def _require_the_result_fits(
    target: str, target_sha: str, branches: dict[str, dict[str, Any]]
) -> None:
    """Refuse the run now when its last step could not fast-forward the checkout of *target*.

    That step runs after every merge, every test and the approval. Where the target
    is open in a working tree, a file that git does not track there and that is in the
    place of a file that merging one of the branches would write stops it, so it is
    looked for here, before anything is merged.
    """
    listing = pipeline_ops.git("worktree", "list", "--porcelain")
    if f"branch {pipeline_ops.branch_reference(target)}" not in listing.splitlines():
        return
    directory = pipeline_ops.directory_of(target)
    for name, branch in branches.items():
        if branch["unrelated"]:
            continue
        tree = _tree_of_merging(target_sha, branch["sha"])
        try:
            pipeline_ops.require_nothing_in_the_way_of([tree], directory)
        except pipeline_ops.PlanError as error:
            raise pipeline_ops.PlanError(
                f"merging '{name}' would write over files of yours. {error}"
            ) from error


def _target(raw: Any) -> str:
    target = _local_branch(str(raw or "").strip() or _mainline())
    if pipeline_ops.git_status(
        "show-ref", "--verify", "--quiet", f"refs/heads/{target}"
    ).returncode:
        raise pipeline_ops.PlanError(f"the target '{target}' is not a local branch")
    return target


def _mainline() -> str:
    """The configured mainline, or the repository's trunk where none is configured."""
    config = pipeline_ops.workspace_root() / ".artalized" / "config.json"
    configured = json.loads(config.read_text()).get("mainline_branch") if config.is_file() else None
    return str(configured or pipeline_ops.configuration()["root"])


def _survey(names: list[str], target: str, target_sha: str) -> dict[str, dict[str, Any]]:
    """Return, per branch, its commit, its changed files and what it collides with."""
    branches = {}
    for name in names:
        sha = _commit_of(name)
        base = integration.merge_base(target_sha, sha)
        branches[name] = {
            "sha": sha,
            "unrelated": base is None,
            "files": [] if base is None else integration.changed_files(base, sha),
            "collisions": {},
        }
    for index, name in enumerate(names):
        branch = branches[name]
        if branch["unrelated"]:
            continue
        others = [(target, target_sha)] + [
            (other, branches[other]["sha"])
            for other in names[index + 1 :]
            if not branches[other]["unrelated"]
        ]
        for other, sha in others:
            files = integration.trial_merge(sha, branch["sha"])
            if files:
                branch["collisions"][other] = files
                if other != target:
                    branches[other]["collisions"][name] = files
    for branch in branches.values():
        branch["contains"] = sorted(
            other
            for other, candidate in branches.items()
            if candidate["sha"] != branch["sha"]
            and integration.is_ancestor(candidate["sha"], branch["sha"])
        )
    return branches


def _order(branches: dict[str, dict[str, Any]]) -> list[str]:
    """A contained branch first; then fewest collisions, fewest changed files, name."""
    order: list[str] = []
    while len(order) < len(branches):
        ready = [
            name
            for name, branch in branches.items()
            if name not in order and set(branch["contains"]) <= set(order)
        ]
        order.append(
            min(
                ready,
                key=lambda name: (
                    len(branches[name]["collisions"]),
                    len(branches[name]["files"]),
                    name,
                ),
            )
        )
    return order


def _text_conflicts(count: int) -> str:
    """Say how many trial merges of a branch ended in a text conflict."""
    if count == 0:
        return "no text conflicts"
    return f"{count} text conflict" if count == 1 else f"{count} text conflicts"


def _report(target: str, branches: dict[str, dict[str, Any]], order: list[str]) -> str:
    lines = [f"Trial merges against '{target}' and between the branches:"]
    for name in sorted(branches):
        branch = branches[name]
        if branch["unrelated"]:
            lines.append(f"- {name}: shares no history with {target}")
        elif not branch["collisions"]:
            lines.append(f"- {name}: no text conflicts")
        else:
            for other, files in sorted(branch["collisions"].items()):
                lines.append(f"- {name}: text conflict with {other} in {', '.join(sorted(files))}")
    lines.append("")
    lines.append("Merge order:")
    for position, name in enumerate(order, start=1):
        branch = branches[name]
        contains = f", contains {', '.join(branch['contains'])}" if branch["contains"] else ""
        lines.append(
            f"{position}. {name} ({_text_conflicts(len(branch['collisions']))}, "
            f"{len(branch['files'])} changed files{contains})"
        )
    return "\n".join(lines)


def main() -> None:
    payload = pipeline_ops.read_payload()
    try:
        resolve = str(payload.get("resolve") or integration.AGENT).strip()
        if resolve not in (integration.AGENT, integration.OFF):
            raise pipeline_ops.PlanError(f"'resolve' is 'agent' or 'off', not '{resolve}'")
        key = integration.run_key()
        integration.remove_stale_worktrees()
        target = _target(payload.get("target_branch"))
        names = [name for name in _names(payload.get("branches")) if name != target]
        target_sha = integration.resolve_commit(f"refs/heads/{target}")
        branches = _survey(names, target, target_sha)
        order = _order(branches)
        report = _report(target, branches, order)
        check_only = str(payload.get("check_only")).strip().lower() in _TRUE
        if not check_only:
            _require_the_result_fits(target, target_sha, branches)
        integration.save_state(
            {
                "key": key,
                "target": target,
                "target_sha": target_sha,
                "resolve": resolve,
                "branches": branches,
                "order": order,
                "survey": report,
                "records": {},
            }
        )
    except pipeline_ops.PlanError as error:
        pipeline_ops.fail(f"integrate: {error}")
        return
    print(report)
    integration.write_outputs(report=report, check_only=check_only, state=key)


if __name__ == "__main__":
    main()
