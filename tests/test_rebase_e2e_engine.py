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

"""Full engine-runtime e2e for the shipped ``rebase`` pipeline.

Drives the second shipped git pipeline to completion through the same headless
e2e harness used by ``test_optimize_e2e_engine``, demonstrating the harness
is generic across more than one pipeline. The shipped ``rebase`` pack is
installed into a throwaway git workspace and run with deterministic inputs:

- scripted HITL answers for the source/target prompts,
- a scripted ``route_rebase_result`` route of ``clean`` (no conflicts, so the
  ``agent_rebase`` node is skipped),
- a scripted ``route_push_approval`` route of ``auto`` (no push-approval gate).

Both the ``clean`` rebase branch and the ``auto`` push branch are referenced
ONLY by their downstream ``merge`` node's ``converge`` list, so this run also
exercises the converge branch-key activation fix on a second pipeline.

Asserts the run reaches the terminal ``complete`` state with the feature
branch force-pushed to the remote.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("artalized_pipeline")

from artalized_pipeline.deploy import deploy_pack
from artalized_pipeline.runner import NodeExecutionError, ScriptedFixture

# Root of the Artalized repository — two levels above pipeline/tests/.



def _platform_root() -> Path:
    """The scratch platform root conftest points the engine at (its `packs/` holds this pack)."""
    return Path(os.environ["ARTALIZED_PACK_SOURCE"]).parent


def _run(cmd, cwd, env):
    """Run a command, asserting a zero exit and returning the completed process."""
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env, check=False)
    assert result.returncode == 0, (
        f"command {cmd!r} failed (rc={result.returncode}):\n"
        f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}"
    )
    return result


def _git(args, cwd, env):
    return _run(["git"] + args, cwd=cwd, env=env)


def _init_repo_with_remote(workspace: Path) -> dict:
    """Init ``workspace`` as a git repo wired to a bare remote inside it.

    Shared by both seed helpers below: env construction, bare-remote init,
    repo init/config, origin wiring and the ``.git/info/exclude`` contents are
    identical regardless of which branch-specific history a seed helper then
    authors, so this is the single place that setup lives.

    Returns the subprocess ``env`` to use for all further git commands.
    """
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@test.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@test.com",
        }
    )

    # The bare remote lives inside the workspace because the script nodes that
    # push to it run confined to that workspace: a remote on the host
    # filesystem outside it is precisely the ambient reach the sandbox denies.
    # It is listed in .git/info/exclude below so it never enters the history.
    remote = workspace / "remote.git"
    remote.mkdir(parents=True, exist_ok=True)
    _git(["init", "--bare", str(remote)], cwd=workspace.parent, env=env)

    _git(["init", str(workspace)], cwd=workspace.parent, env=env)
    _git(["config", "user.email", "test@test.com"], cwd=workspace, env=env)
    _git(["config", "user.name", "Test User"], cwd=workspace, env=env)
    _git(["remote", "add", "origin", str(remote)], cwd=workspace, env=env)

    exclude = workspace / ".git" / "info" / "exclude"
    exclude.write_text(".artalized/\nstate.db*\n*.yaml\nremote.git/\n")

    return env


def _seed_git_repo(workspace: Path) -> tuple[str, dict]:
    """Seed the workspace as a git repo with a bare remote, on a feature branch.

    The feature branch carries two commits ahead of ``master`` that apply
    cleanly when rebased onto ``origin/master`` (no divergence), so
    ``attempt-rebase.sh`` reports a clean rebase. Harness scaffolding is
    excluded from git so the precondition clean-tree check passes.

    Returns ``(feature_branch, env)``.
    """
    env = _init_repo_with_remote(workspace)

    (workspace / "readme.txt").write_text("initial")
    _git(["add", "readme.txt"], cwd=workspace, env=env)
    _git(["commit", "-m", "chore: initial commit"], cwd=workspace, env=env)
    _git(["push", "-u", "origin", "master"], cwd=workspace, env=env)

    feature = "feature-rebase-e2e"
    _git(["checkout", "-b", feature], cwd=workspace, env=env)

    (workspace / "feature_a.py").write_text("def a(): pass")
    _git(["add", "feature_a.py"], cwd=workspace, env=env)
    _git(["commit", "-m", "feat: add feature a"], cwd=workspace, env=env)

    (workspace / "feature_b.py").write_text("def b(): pass")
    _git(["add", "feature_b.py"], cwd=workspace, env=env)
    _git(["commit", "-m", "feat: add feature b"], cwd=workspace, env=env)

    _git(["push", "-u", "origin", feature], cwd=workspace, env=env)

    return feature, env


def _install_rebase(e2e_harness) -> Path:
    """Deploy the shipped rebase pack and wire a scripted binding."""
    workspace = e2e_harness.workspace_root
    deploy_pack(_platform_root(), "git-ops", workspace)

    e2e_harness.write_binding(
        "rebase",
        resolve={
            "rebase": "rebase",
            "route-rebase-result": "route-rebase-result",
            "route-push-approval": "route-push-approval",
        },
        profile="scripted",
    )

    # No push-approval gate: the route_push_approval agent_router node's real
    # additional_context reads .artalized/config.json and the scripted route
    # is 'auto', so this matches a config without push_approval_required.
    (workspace / ".artalized" / "config.json").write_text("{}")

    return workspace / ".artalized" / "packs-fetched" / "git-ops" / "pipelines" / "rebase.yaml"


def _seed_conflicting_git_repo(workspace: Path) -> tuple[str, dict]:
    """Seed a workspace whose feature branch conflicts with ``master`` on rebase.

    Both ``master`` and the feature branch modify the same line of
    ``readme.txt`` after the branch point, so ``git rebase origin/master``
    aborts with a conflict on that file (making ``attempt-rebase.sh`` report
    ``{"status": "conflicts"}``) and a real re-run of the rebase (performed by
    the conflict-resolving fixture below, standing in for the agent's own
    ``git rebase origin/<target>`` step per its ``context.md`` instructions)
    hits the same conflict and must resolve it.

    Returns ``(feature_branch, env)``.
    """
    env = _init_repo_with_remote(workspace)

    (workspace / "readme.txt").write_text("base\n")
    _git(["add", "readme.txt"], cwd=workspace, env=env)
    _git(["commit", "-m", "chore: initial commit"], cwd=workspace, env=env)
    _git(["push", "-u", "origin", "master"], cwd=workspace, env=env)

    feature = "feature-rebase-conflict-e2e"
    _git(["checkout", "-b", feature], cwd=workspace, env=env)

    # Modify (not append to) the existing line so the patch touches the same
    # line master also changes below -- an addition after unchanged context
    # applies cleanly under git's patch-based rebase and would not conflict.
    (workspace / "readme.txt").write_text("feature change\n")
    _git(["add", "readme.txt"], cwd=workspace, env=env)
    _git(["commit", "-m", "feat: change readme on feature"], cwd=workspace, env=env)
    _git(["push", "-u", "origin", feature], cwd=workspace, env=env)

    # Diverge master AFTER the feature branch was pushed, modifying the same
    # line, so rebasing the feature branch onto the new master conflicts.
    _git(["checkout", "master"], cwd=workspace, env=env)
    (workspace / "readme.txt").write_text("master change\n")
    _git(["add", "readme.txt"], cwd=workspace, env=env)
    _git(["commit", "-m", "chore: change readme on master"], cwd=workspace, env=env)
    _git(["push", "origin", "master"], cwd=workspace, env=env)

    _git(["checkout", feature], cwd=workspace, env=env)

    return feature, env


def _open_in_worktree(workspace: Path, feature: str, env: dict) -> Path:
    """Move the feature branch from the main checkout into a linked worktree inside it.

    The main checkout is left on ``master`` with an uncommitted change, which a rebase that
    stays in the worktree neither needs clean nor touches.
    """
    worktree = workspace / ".worktrees" / "feature"
    _git(["checkout", "master"], cwd=workspace, env=env)
    _git(["worktree", "add", str(worktree), feature], cwd=workspace, env=env)
    (workspace / "readme.txt").write_text("work in progress\n")
    return worktree


def _assert_main_checkout_untouched(workspace: Path, env: dict) -> None:
    branch = _git(["branch", "--show-current"], cwd=workspace, env=env).stdout.strip()
    assert branch == "master"
    assert (workspace / "readme.txt").read_text() == "work in progress\n"


class _ConflictResolvingFixture(ScriptedFixture):
    """A :class:`ScriptedFixture` that performs the agent's real git work.

    The engine's scripted ``ai_tool`` only ever returns a fixtured string for
    an agent node -- it has no way to run real commands, because the
    production ``agent_rebase`` node's actual conflict resolution happens
    through the AI tool's own Bash/Read/Edit tool calls (see
    ``packs/git-ops/nodes/rebase/context.md`` Phase 2/2a), which the
    scripted/mock ai_tool stand-ins do not execute.

    To exercise the conflict path end-to-end through the real engine, this
    fixture performs exactly the git operations the agent's own instructions
    describe -- re-running ``git rebase origin/<target>`` (the earlier
    ``attempt-rebase.sh`` step already aborted, per its own contract, to
    leave a clean tree for routing) and resolving the resulting conflict by
    keeping both sides' changes -- deterministically in place of the agent's
    non-deterministic reasoning, so the surrounding pipeline mechanics
    (routing, merge convergence, apply-to-working, push) are proven against a
    genuinely conflicted-then-resolved temp branch rather than a stubbed one.
    """

    def __init__(self, workspace_root: Path, env: dict, target_branch: str, **kwargs):
        super().__init__(**kwargs)
        self._workspace_root = workspace_root
        self._env = env
        self._target_branch = target_branch

    def agent_output(self, node_id: str) -> str:
        if node_id == "agent_rebase":
            self._resolve_conflicts()
        return super().agent_output(node_id)

    def _resolve_conflicts(self) -> None:
        rebase = subprocess.run(
            ["git", "rebase", f"origin/{self._target_branch}"],
            cwd=self._workspace_root,
            env=self._env,
            capture_output=True,
            text=True,
        )
        assert rebase.returncode != 0, (
            "expected the re-run rebase to conflict, but it succeeded cleanly: "
            f"{rebase.stdout!r} {rebase.stderr!r}"
        )

        status = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=self._workspace_root,
            env=self._env,
            capture_output=True,
            text=True,
            check=True,
        )
        conflicted_files = [f for f in status.stdout.splitlines() if f]
        assert conflicted_files, "expected at least one conflicted file"

        for rel_path in conflicted_files:
            path = self._workspace_root / rel_path
            # Preserve both sides' changes rather than blindly favoring
            # either, per the agent's own conflict-resolution instructions.
            path.write_text("base\nmaster change\nfeature change\n")
            subprocess.run(
                ["git", "add", rel_path],
                cwd=self._workspace_root,
                env=self._env,
                check=True,
            )

        continue_env = dict(self._env)
        continue_env["GIT_EDITOR"] = "true"
        # Bounded to the number of feature commits (plus slack): each
        # iteration resolves at most one conflicting commit, so the rebase
        # cannot legitimately need more turns than that. This guards against
        # an unbounded spin when `--continue` fails for a reason other than a
        # new conflict (e.g. a hook failure or locked index) -- in that case
        # `git diff --diff-filter=U` reports no unmerged files, nothing gets
        # staged, and the next iteration would otherwise fail identically
        # forever.
        max_iterations = 10
        for _ in range(max_iterations):
            if not any(
                Path(
                    _git(
                        ["rev-parse", "--path-format=absolute", "--git-path", state],
                        cwd=self._workspace_root,
                        env=self._env,
                    ).stdout.strip()
                ).exists()
                for state in ("rebase-merge", "rebase-apply")
            ):
                break

            result = subprocess.run(
                ["git", "rebase", "--continue"],
                cwd=self._workspace_root,
                env=continue_env,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                continue

            # Another conflicting commit further up the branch; resolve it
            # the same way before continuing -- unless `--continue` failed
            # for a reason other than a new conflict, in which case there is
            # nothing to stage and retrying would fail identically forever.
            status = subprocess.run(
                ["git", "diff", "--name-only", "--diff-filter=U"],
                cwd=self._workspace_root,
                env=self._env,
                capture_output=True,
                text=True,
                check=True,
            )
            conflicted = [f for f in status.stdout.splitlines() if f]
            assert conflicted, (
                "'git rebase --continue' failed with no unmerged files -- "
                f"not a new conflict (rc={result.returncode}):\n"
                f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}"
            )
            for rel_path in conflicted:
                (self._workspace_root / rel_path).write_text(
                    "base\nmaster change\nfeature change\n"
                )
                subprocess.run(
                    ["git", "add", rel_path],
                    cwd=self._workspace_root,
                    env=self._env,
                    check=True,
                )
        else:
            raise AssertionError(
                f"rebase did not complete within {max_iterations} '--continue' iterations"
            )


class _EditingFixture(_ConflictResolvingFixture):
    """Resolves the conflicts, then edits a tracked file the way a user does while a run works."""

    def _resolve_conflicts(self) -> None:
        super()._resolve_conflicts()
        with (self._workspace_root / "readme.txt").open("a") as handle:
            handle.write("edited during the run\n")


class _GivingUpFixture(_ConflictResolvingFixture):
    """Starts the rebase and aborts it, the way the agent does for a conflict it cannot resolve."""

    def _resolve_conflicts(self) -> None:
        subprocess.run(
            ["git", "rebase", f"origin/{self._target_branch}"],
            cwd=self._workspace_root,
            env=self._env,
            capture_output=True,
            check=False,
        )
        _git(["rebase", "--abort"], cwd=self._workspace_root, env=self._env)


class _SkippingFixture(_ConflictResolvingFixture):
    """Starts the rebase and skips every commit that stops it, which empties the branch."""

    def _resolve_conflicts(self) -> None:
        subprocess.run(
            ["git", "rebase", f"origin/{self._target_branch}"],
            cwd=self._workspace_root,
            env=self._env,
            capture_output=True,
            check=False,
        )
        while (self._workspace_root / ".git" / "rebase-merge").exists():
            _git(["rebase", "--skip"], cwd=self._workspace_root, env=self._env)


class TestGitRebaseEngineRuntimeE2E:
    """The shipped rebase pipeline runs to completion under the engine."""

    def test_clean_auto_path_runs_to_completion(self, e2e_harness):
        """Clean rebase + auto push drives the pipeline to terminal 'complete'."""
        feature, env = _seed_git_repo(e2e_harness.workspace_root)
        pipeline_path = _install_rebase(e2e_harness)

        result = e2e_harness.run(
            "rebase",
            pipeline_path,
            scripted_fixture=ScriptedFixture(
                agent_router_routes={
                    "route_rebase_result": "clean",
                    "route_push_approval": "auto",
                },
            ),
            # source/target are external trigger inputs, not interactive prompts. Empty
            # target resolves to mainline master. The push-approval gate is skipped on
            # the auto route, so no HITL answers.
            initial_inputs={"source_branch": feature, "target_branch": ""},
        )

        result.assert_complete()
        result.assert_node_output("route_rebase_result", "clean")
        result.assert_node_output("route_push_approval", "auto")
        # Clean route: the conflict-resolution agent and push-approval gate
        # never run; both merges converge from their converge-only branches.
        assert not result.instance_rows("agent_rebase")
        assert not result.instance_rows("hitl_push_approval")
        result.assert_node_completed("merge_rebase_paths")
        result.assert_node_completed("merge_push_approval")
        result.assert_node_completed("push_to_remote")

        # The feature branch was force-pushed to the remote.
        remote_head = _git(
            ["rev-parse", f"origin/{feature}"], cwd=e2e_harness.workspace_root, env=env
        ).stdout.strip()
        local_head = _git(
            ["rev-parse", "HEAD"], cwd=e2e_harness.workspace_root, env=env
        ).stdout.strip()
        assert remote_head == local_head, (
            f"remote {feature} ({remote_head}) does not match local HEAD ({local_head})"
        )

    def test_conflict_path_agent_resolves_and_runs_to_completion(self, e2e_harness):
        """Conflicting rebase routes through agent_rebase and still completes.

        The feature branch conflicts with ``master`` on ``readme.txt``.
        ``attempt-rebase.sh`` reports ``conflicts``, ``route_rebase_result``
        routes to ``agent_rebase``, and the conflict-resolving fixture
        performs the same git operations the real agent's own instructions
        describe (re-run the rebase, resolve the conflict preserving both
        sides, continue) directly against the temp branch in the workspace.
        The pipeline then proceeds through ``merge_rebase_paths``,
        ``apply_to_working``, the auto push route, and ``push_to_remote`` --
        exercising the full conflict path with no manual intervention beyond
        the pipeline's own configured HITL gates (none are hit here, since
        push approval is not required).
        """
        feature, env = _seed_conflicting_git_repo(e2e_harness.workspace_root)
        pipeline_path = _install_rebase(e2e_harness)

        fixture = _ConflictResolvingFixture(
            workspace_root=e2e_harness.workspace_root,
            env=env,
            target_branch="master",
            agent_router_routes={
                "route_rebase_result": "conflicts",
                "route_push_approval": "auto",
            },
            # The rebase contract declares a typed `rebase_result` output
            # (see packs/git-ops/contracts/rebase.json); a JSON object is
            # the established e2e convention for seeding a typed agent output
            # (see test_optimize_e2e_engine.py), so it is captured into
            # the variable store the same way a real `write_output` call
            # would be, rather than failing schema validation and retrying.
            agent_outputs={"agent_rebase": json.dumps({"rebase_result": "conflicts"})},
        )

        result = e2e_harness.run(
            "rebase",
            pipeline_path,
            scripted_fixture=fixture,
            initial_inputs={"source_branch": feature, "target_branch": ""},
        )

        result.assert_complete()
        result.assert_node_output("route_rebase_result", "conflicts")
        result.assert_node_output("route_push_approval", "auto")
        result.assert_node_completed("agent_rebase")
        result.assert_node_completed("merge_rebase_paths")
        result.assert_node_completed("apply_to_working")
        result.assert_node_completed("merge_push_approval")
        result.assert_node_completed("push_to_remote")
        # The clean route's nodes never ran on this path.
        assert not result.instance_rows("hitl_push_approval")

        # The feature branch was force-pushed to the remote, carrying the
        # conflict resolution (both sides preserved) rather than either
        # branch's original content.
        remote_head = _git(
            ["rev-parse", f"origin/{feature}"], cwd=e2e_harness.workspace_root, env=env
        ).stdout.strip()
        local_head = _git(
            ["rev-parse", "HEAD"], cwd=e2e_harness.workspace_root, env=env
        ).stdout.strip()
        assert remote_head == local_head, (
            f"remote {feature} ({remote_head}) does not match local HEAD ({local_head})"
        )

        readme = (e2e_harness.workspace_root / "readme.txt").read_text()
        assert "master change" in readme
        assert "feature change" in readme

        master_head = _git(
            ["rev-parse", "origin/master"], cwd=e2e_harness.workspace_root, env=env
        ).stdout.strip()
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", master_head, local_head],
            cwd=e2e_harness.workspace_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ancestor.returncode == 0, (
            "the resolved feature branch must be rebased on top of master, "
            f"i.e. master ({master_head}) must be an ancestor of HEAD ({local_head})"
        )

    def test_a_change_made_during_the_run_survives_it(self, e2e_harness):
        """An edit made in the checkout while the agent works is still there after the run."""
        workspace = e2e_harness.workspace_root
        feature, env = _seed_conflicting_git_repo(workspace)
        pipeline_path = _install_rebase(e2e_harness)

        result = e2e_harness.run(
            "rebase",
            pipeline_path,
            scripted_fixture=_EditingFixture(
                workspace_root=workspace,
                env=env,
                target_branch="master",
                agent_router_routes={
                    "route_rebase_result": "conflicts",
                    "route_push_approval": "auto",
                },
                agent_outputs={"agent_rebase": json.dumps({"rebase_result": "conflicts"})},
            ),
            initial_inputs={"source_branch": feature, "target_branch": ""},
        )

        result.assert_complete()
        result.assert_node_completed("push_to_remote")
        assert _git(["branch", "--show-current"], cwd=workspace, env=env).stdout.strip() == feature
        assert _git(["status", "--porcelain"], cwd=workspace, env=env).stdout == " M readme.txt\n"
        assert (workspace / "readme.txt").read_text().endswith("edited during the run\n")
        head = _git(["rev-parse", "HEAD"], cwd=workspace, env=env).stdout
        assert _git(["rev-parse", f"origin/{feature}"], cwd=workspace, env=env).stdout == head
        _git(["merge-base", "--is-ancestor", "origin/master", "HEAD"], cwd=workspace, env=env)

    def test_a_rebase_the_agent_gave_up_fails_the_run_and_pushes_nothing(self, e2e_harness):
        """A run whose conflicts were not resolved ends as failed; no branch moves, here or on
        the remote."""
        workspace = e2e_harness.workspace_root
        feature, env = _seed_conflicting_git_repo(workspace)
        # A commit that the remote does not have: a push of the branch would show there.
        (workspace / "local.txt").write_text("local\n")
        _git(["add", "local.txt"], cwd=workspace, env=env)
        _git(["commit", "-m", "feat: local only"], cwd=workspace, env=env)
        local_tip = _git(["rev-parse", feature], cwd=workspace, env=env).stdout
        remote_tip = _git(["rev-parse", f"origin/{feature}"], cwd=workspace, env=env).stdout
        pipeline_path = _install_rebase(e2e_harness)

        with pytest.raises(NodeExecutionError, match="was not rebased") as failure:
            e2e_harness.run(
                "rebase",
                pipeline_path,
                scripted_fixture=_GivingUpFixture(
                    workspace_root=workspace,
                    env=env,
                    target_branch="master",
                    agent_router_routes={
                        "route_rebase_result": "conflicts",
                        "route_push_approval": "auto",
                    },
                    agent_outputs={"agent_rebase": json.dumps({"rebase_result": "conflicts"})},
                ),
                initial_inputs={"source_branch": feature, "target_branch": ""},
            )

        assert "Nothing was applied and nothing is pushed." in str(failure.value)
        assert _git(["rev-parse", feature], cwd=workspace, env=env).stdout == local_tip
        remote = workspace / "remote.git"
        assert _git(["rev-parse", feature], cwd=remote, env=env).stdout == remote_tip

    def test_a_rebase_that_skipped_the_commits_fails_the_run_and_pushes_nothing(self, e2e_harness):
        """A run whose agent skipped the commits of the branch ends as failed; the branch stays,
        here and on the remote."""
        workspace = e2e_harness.workspace_root
        feature, env = _seed_conflicting_git_repo(workspace)
        local_tip = _git(["rev-parse", feature], cwd=workspace, env=env).stdout
        remote_tip = _git(["rev-parse", f"origin/{feature}"], cwd=workspace, env=env).stdout
        pipeline_path = _install_rebase(e2e_harness)

        with pytest.raises(NodeExecutionError, match="left out these of its commits") as failure:
            e2e_harness.run(
                "rebase",
                pipeline_path,
                scripted_fixture=_SkippingFixture(
                    workspace_root=workspace,
                    env=env,
                    target_branch="master",
                    agent_router_routes={
                        "route_rebase_result": "conflicts",
                        "route_push_approval": "auto",
                    },
                    agent_outputs={"agent_rebase": json.dumps({"rebase_result": "conflicts"})},
                ),
                initial_inputs={"source_branch": feature, "target_branch": ""},
            )

        assert "feat: change readme on feature" in str(failure.value)
        assert "Nothing was applied and nothing is pushed." in str(failure.value)
        assert _git(["rev-parse", feature], cwd=workspace, env=env).stdout == local_tip
        remote = workspace / "remote.git"
        assert _git(["rev-parse", feature], cwd=remote, env=env).stdout == remote_tip

    @pytest.mark.parametrize("answer", ["no", "yes"])
    def test_the_push_approval_decides_whether_the_branch_is_pushed(self, e2e_harness, answer):
        """The rebased branch reaches the remote only when the answer is yes; any other answer ends
        the run as failed, with the branch rebased here and unchanged there."""
        workspace = e2e_harness.workspace_root
        feature, env = _seed_git_repo(workspace)
        _git(["checkout", "master"], cwd=workspace, env=env)
        (workspace / "advance.txt").write_text("advance")
        _git(["add", "advance.txt"], cwd=workspace, env=env)
        _git(["commit", "-m", "chore: advance master"], cwd=workspace, env=env)
        _git(["push", "origin", "master"], cwd=workspace, env=env)
        _git(["checkout", feature], cwd=workspace, env=env)
        remote = workspace / "remote.git"
        remote_tip = _git(["rev-parse", feature], cwd=remote, env=env).stdout
        pipeline_path = _install_rebase(e2e_harness)
        (workspace / ".artalized" / "config.json").write_text('{"push_approval_required": true}')

        def run():
            return e2e_harness.run(
                "rebase",
                pipeline_path,
                scripted_fixture=ScriptedFixture(
                    agent_router_routes={
                        "route_rebase_result": "clean",
                        "route_push_approval": "approval-needed",
                    },
                ),
                hitl_answers=[answer],
                initial_inputs={"source_branch": feature, "target_branch": ""},
            )

        if answer == "yes":
            run().assert_complete()
        else:
            with pytest.raises(NodeExecutionError, match="Push not approved, so nothing was pushed"):
                run()

        local_tip = _git(["rev-parse", feature], cwd=workspace, env=env).stdout
        assert local_tip != remote_tip
        pushed_tip = _git(["rev-parse", feature], cwd=remote, env=env).stdout
        assert pushed_tip == (local_tip if answer == "yes" else remote_tip)

    def test_branch_open_in_a_worktree_is_rebased_there(self, e2e_harness):
        """The rebase runs in the worktree that holds the branch, not in the main checkout."""
        workspace = e2e_harness.workspace_root
        feature, env = _seed_git_repo(workspace)
        worktree = _open_in_worktree(workspace, feature, env)
        (workspace / "advance.txt").write_text("advance")
        _git(["add", "advance.txt"], cwd=workspace, env=env)
        _git(["commit", "-m", "chore: advance master"], cwd=workspace, env=env)
        _git(["push", "origin", "master"], cwd=workspace, env=env)
        pipeline_path = _install_rebase(e2e_harness)

        result = e2e_harness.run(
            "rebase",
            pipeline_path,
            scripted_fixture=ScriptedFixture(
                agent_router_routes={
                    "route_rebase_result": "clean",
                    "route_push_approval": "auto",
                },
            ),
            initial_inputs={"source_branch": feature, "target_branch": ""},
        )

        result.assert_complete()
        result.assert_node_completed("push_to_remote")
        assert (worktree / "advance.txt").exists()
        assert (worktree / "feature_b.py").exists()
        self._assert_worktree_pushed(worktree, feature, env)
        _assert_main_checkout_untouched(workspace, env)

    def test_conflict_in_a_worktree_is_resolved_there(self, e2e_harness):
        """The conflict path starts the agent in the worktree and lands its result there."""
        workspace = e2e_harness.workspace_root
        feature, env = _seed_conflicting_git_repo(workspace)
        worktree = _open_in_worktree(workspace, feature, env)
        pipeline_path = _install_rebase(e2e_harness)

        result = e2e_harness.run(
            "rebase",
            pipeline_path,
            scripted_fixture=_ConflictResolvingFixture(
                workspace_root=worktree,
                env=env,
                target_branch="master",
                agent_router_routes={
                    "route_rebase_result": "conflicts",
                    "route_push_approval": "auto",
                },
                agent_outputs={"agent_rebase": json.dumps({"rebase_result": "conflicts"})},
            ),
            initial_inputs={"source_branch": feature, "target_branch": ""},
        )

        result.assert_complete()
        result.assert_node_completed("agent_rebase")
        readme = (worktree / "readme.txt").read_text()
        assert "master change" in readme
        assert "feature change" in readme
        self._assert_worktree_pushed(worktree, feature, env)
        _assert_main_checkout_untouched(workspace, env)

    @staticmethod
    def _assert_worktree_pushed(worktree: Path, feature: str, env: dict) -> None:
        """The worktree is back on the feature branch, rebased, clean and pushed."""
        assert _git(["branch", "--show-current"], cwd=worktree, env=env).stdout.strip() == feature
        assert not _git(["status", "--porcelain"], cwd=worktree, env=env).stdout
        head = _git(["rev-parse", "HEAD"], cwd=worktree, env=env).stdout
        assert _git(["rev-parse", f"origin/{feature}"], cwd=worktree, env=env).stdout == head
        _git(["merge-base", "--is-ancestor", "origin/master", "HEAD"], cwd=worktree, env=env)
        assert not _git(["branch", "--list", "*-rebase"], cwd=worktree, env=env).stdout
