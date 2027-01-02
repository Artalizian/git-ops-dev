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

"""The branch topology of a repository: each branch's type, parent and merge strategy.

Git stores none of the three. They follow from the rules in `topology.json`, which a workspace
overrides in `.artalized/branch-ops.json`. `land` and `update` resolve the branch they act
on here, and Branch Atlas, which includes a pinned copy of this file, draws its graph from the same
rules. So a branch lands where the graph draws its edge.

Everything that touches git goes through `GitSource`.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

PACKAGED_TOPOLOGY = Path(__file__).resolve().parent / "topology.json"
WORKSPACE_CONFIGURATION = Path(".artalized") / "branch-ops.json"

_GIT_TIMEOUT_SECONDS = 15

_REMOTE_DEFAULT = "refs/remotes/origin/HEAD"
_COMMON_TRUNKS = ("main", "master")
_LESS_COMMON_TRUNKS = ("trunk",)


class GitError(Exception):
    """A git invocation that could not be completed or was refused."""


class GitSource:
    """Read-only git plumbing against one repository path."""

    def __init__(self, repository_path: Path | str) -> None:
        self.repository_path = Path(repository_path)

    def run(self, *arguments: str) -> str:
        """Return the stdout of one git invocation, raising on refusal."""
        completed = self.invoke(*arguments)
        if completed.returncode != 0:
            raise GitError(
                f"git {' '.join(arguments)} failed: {completed.stderr.strip()}"
            )
        return completed.stdout

    def succeeds(self, *arguments: str) -> bool:
        """Return whether one git invocation exited zero.

        Git's predicate commands answer by exit status rather than on stdout, so
        they need a caller that reads the status instead of treating a non-zero
        exit as a failure.
        """
        return self.invoke(*arguments).returncode == 0

    def invoke(
        self, *arguments: str, environment: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess:
        """Return the completed git process, whatever its exit status."""
        command = ["git", "-C", str(self.repository_path), *arguments]
        try:
            completed = subprocess.run(
                command,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=_GIT_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GitError(f"git could not be run: {error}") from error
        return completed


def load_configuration(workspace_root: Path | str) -> dict[str, Any]:
    """Return the packaged topology, overlaid with the workspace's overrides.

    The workspace file is optional and shallow-merged, so a deployment overrides
    the repository path or the repo label without restating the type rules.
    """
    configuration = json.loads(PACKAGED_TOPOLOGY.read_text())
    override_path = Path(workspace_root) / WORKSPACE_CONFIGURATION
    overrides = json.loads(override_path.read_text()) if override_path.is_file() else {}
    configuration.update(overrides)
    _validate_fallback_type(configuration)
    if "repoLabel" not in overrides:
        configuration["repoLabel"] = Path(workspace_root).resolve().name
    if "root" not in overrides:
        configuration["root"] = _detect_trunk(GitSource(workspace_root), configuration["root"])
    return configuration


def _detect_trunk(source: GitSource, packaged_trunk: str) -> str:
    """Return the trunk of the repository, so that no configuration is needed.

    `main` and `master` come before the remote's default branch, because a
    repository that works on `develop` often makes that its default branch while
    the trunk stays `main`. The remote decides when both names exist.
    """
    try:
        names = non_empty_lines(
            source.run("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads")
        )
        remote_default = source.run(
            "for-each-ref", "--format=%(symref:lstrip=3)", _REMOTE_DEFAULT
        ).strip()
    except GitError:
        return packaged_trunk
    candidates = [*_COMMON_TRUNKS, remote_default, *_LESS_COMMON_TRUNKS]
    if remote_default in _COMMON_TRUNKS:
        candidates.insert(0, remote_default)
    if len(names) == 1:
        candidates += names
    return next((name for name in candidates if name in names), packaged_trunk)


def detect_mainline(workspace_root: Path | str) -> str:
    """Return the branch that commits must not land on by accident.

    Unlike the trunk of the branch graph, it is never guessed from a repository's only
    branch, and it is found when it exists on the remote alone.
    """
    source = GitSource(workspace_root)
    try:
        names = non_empty_lines(
            source.run(
                "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads", "refs/remotes/origin"
            )
        )
        remote_default = source.run(
            "for-each-ref", "--format=%(symref:lstrip=3)", _REMOTE_DEFAULT
        ).strip()
    except GitError:
        names, remote_default = [], ""
    known = {name.removeprefix("origin/") for name in names}
    candidates = [*_COMMON_TRUNKS, remote_default, *_LESS_COMMON_TRUNKS]
    if remote_default in _COMMON_TRUNKS:
        candidates.insert(0, remote_default)
    return next((name for name in candidates if name in known), _COMMON_TRUNKS[0])


def _validate_fallback_type(configuration: dict[str, Any]) -> None:
    """Refuse a declared fallback type that names no type in the table.

    Classification must never silently pick a type nobody declared, so a
    configuration whose fallback does not resolve is refused at load time rather
    than serving branches under a type the deployment never asked for.
    """
    types = configuration.get("types", [])
    declared = configuration.get("fallbackType")
    if not types or declared is None:
        return
    known = [branch_type.get("id") for branch_type in types]
    if declared not in known:
        raise ValueError(
            f'fallbackType "{declared}" names no configured type '
            f"(known types: {', '.join(str(entry) for entry in known)})"
        )


def resolve_branch_topology(source: GitSource, configuration: dict[str, Any], branch_id: str) -> dict[str, Any] | None:
    """Return the derived topology record for one branch, or None when absent.

    The write path resolves the branch it acts on through the same derivation
    the read path serves, so an integration lands where the rendered graph draws
    the edge and under the strategy the rendered edge is labelled with. Only the
    requested branch is resolved; the divergence counts the graph carries are
    not, because no write node reads them.
    """
    branches = read_branches(source)
    branch = _named_branch(branches, branch_id)
    if branch is None:
        return None
    classify_types(branches, configuration)
    branch["parentId"] = resolve_parent(source, branch, branches, configuration)
    return branch


def _named_branch(branches: list[dict[str, Any]], branch_id: str) -> dict[str, Any] | None:
    """Return the record that *branch_id* names, or None when no branch does.

    Git's short name of a branch that shares its name with a tag is
    `heads/<name>`, and a caller that lists branches that way passes it on. A
    branch that really has that name comes first.
    """
    by_id = {entry["id"]: entry for entry in branches}
    return by_id.get(branch_id) or by_id.get(branch_id.removeprefix("heads/"))


def local_branch_name(source: GitSource, branch_id: str) -> str | None:
    """Return the name of the local branch that *branch_id* means, or None when none does."""
    branch = _named_branch(read_branches(source), branch_id)
    return branch["name"] if branch else None


def read_branches(source: GitSource) -> list[dict[str, Any]]:
    """Return one mutable record per local branch."""
    lines = non_empty_lines(
        source.run("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads")
    )
    branches = []
    for name in lines:
        branches.append(
            {
                "id": name,
                "name": name,
                "type": "",
                "parentId": None,
                "strategy": None,
                "ahead": 0,
                "behind": 0,
            }
        )
    return branches


def classify_types(branches: list[dict[str, Any]], configuration: dict[str, Any]) -> None:
    """Populate `type` and `strategy`, which are read from the name alone."""
    types = configuration.get("types", [])
    if not types:
        return
    for branch in branches:
        branch_type = _type_for(branch["name"], configuration)
        branch["type"] = branch_type["id"]
        branch["strategy"] = branch_type.get("strategy")


def resolve_parent(source: GitSource, branch: dict[str, Any], branches: list[dict[str, Any]], configuration: dict[str, Any]) -> str | None:
    """Return the parent branch id for *branch*, or None when it has none here."""
    names = [entry["name"] for entry in branches]
    parent_name = _upstream_for(source, branch, branches, configuration)
    return parent_name if parent_name in names else None


def _type_for(name: str, configuration: dict[str, Any]) -> dict[str, Any]:
    """Classify *name* against the ordered type rules, or the declared fallback.

    A branch matching no pattern stays in the graph under the type the
    configuration declares as its fallback, rather than under whichever type
    happens to be declared last. The root trunk is a trunk whatever its name is.
    """
    types = configuration.get("types", [])
    if name == configuration.get("root"):
        trunk = next((entry for entry in types if entry.get("upstream") is None), None)
        if trunk is not None:
            return trunk
    for branch_type in types:
        if re.search(branch_type["match"], name):
            return branch_type
    return fallback_type(configuration)


def fallback_type(configuration: dict[str, Any]) -> dict[str, Any]:
    """Return the type an unmatched branch is classified with."""
    types = configuration.get("types", [])
    declared = configuration.get("fallbackType")
    # `load_configuration` refuses a declared fallback naming no known type, so
    # the last-declared type is only reached by a configuration that declares
    # no fallback at all.
    return next(
        (branch_type for branch_type in types if branch_type.get("id") == declared),
        types[-1],
    )


def _upstream_for(source: GitSource, branch: dict[str, Any], branches: list[dict[str, Any]], configuration: dict[str, Any]) -> str | None:
    """Return the parent branch name for *branch*, or None when it is a root."""
    types = configuration.get("types", [])
    if not types:
        # A configuration without type rules derives no topology at all: every
        # branch is a root, matching the graph path's no-type-rules early-out.
        # The guard precedes the explicit-parent lookup so that an override
        # cannot resurrect topology on the commits path that the graph path,
        # which early-outs before any parent resolution, does not report.
        return None

    override = configuration.get("parents", {}).get(branch["name"])
    if override is not None:
        return override

    names = [entry["name"] for entry in branches]
    rule = _type_for(branch["name"], configuration).get("upstream")
    if rule is None:
        return None

    resolved = None
    if isinstance(rule, str):
        resolved = rule
    elif isinstance(rule, dict) and rule.get("rule") == "nearest-ancestor":
        resolved = _nearest_ancestor(source, branch, branches, rule)

    if resolved in names:
        return resolved
    # A named upstream that does not exist in this repository falls back to the
    # root trunk, so a branch is never orphaned by a rule written for a topology
    # the repository has not grown yet.
    root = configuration.get("root")
    if root in names and branch["name"] != root:
        return root
    return None


def _nearest_ancestor(source: GitSource, branch: dict[str, Any], branches: list[dict[str, Any]], rule: dict[str, Any]) -> str | None:
    """Return the candidate branch whose merge base with *branch* is the latest.

    Which milestone a task belongs to is not encoded in its name, so it is read
    from history: the candidate the branch most recently diverged from is the one
    it would integrate back into.

    "Most recently" is decided by ancestry rather than by commit timestamp. A
    repository can produce several commits within one second, and it can carry
    rewritten dates, so comparing timestamps would resolve a real ordering into
    an arbitrary tie.

    A candidate counts only when the branch carries a commit unique to it. In a
    connected repository every pair of branches shares some merge base, so
    accepting any merge base would attribute a task branched straight off the
    fallback to an arbitrary candidate and make the declared fallback
    unreachable. A merge base that is itself reachable from the fallback says
    the branch left from the fallback, not from the candidate.
    """
    candidates = [
        entry
        for entry in branches
        if entry["type"] == rule.get("among") and entry["name"] != branch["name"]
    ]
    fallback = rule.get("fallback")
    best_name = None
    best_base = None
    for candidate in candidates:
        try:
            merge_base = source.run(
                "merge-base", f"refs/heads/{candidate['name']}", f"refs/heads/{branch['name']}"
            ).strip()
        except GitError:
            continue
        if not merge_base:
            continue
        if fallback and source.succeeds(
            "merge-base", "--is-ancestor", merge_base, f"refs/heads/{fallback}"
        ):
            continue
        if best_base is None or (
            merge_base != best_base
            and source.succeeds("merge-base", "--is-ancestor", best_base, merge_base)
        ):
            best_name = candidate["name"]
            best_base = merge_base
    if best_name is None:
        return fallback
    return best_name


def non_empty_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]
