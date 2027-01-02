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
"""
Focused per-script tests for the optimize node scripts.

The full optimize pipeline is exercised end-to-end through the real engine by
``tests/test_optimize_e2e_engine.py``. These tests cover the worktree-isolated
strategy, the lightweight plumbing-based rewrite strategy, and per-script
failure modes a happy-path engine run does not reach, each by invoking the
scripts directly with crafted inputs:

- The rewrite runs in a dedicated scratch worktree and never touches the
  caller's working tree or HEAD.
- The pipeline works against a repository with NO ``origin`` remote.
- A source branch checked out in another worktree is refused cleanly.
- verify-tree-integrity preserves the scratch worktree on tree mismatch.
- The lightweight strategy rebuilds the same commits through
  git plumbing against a temporary index, materializing no working copy, and
  produces a tree-identical history to the worktree-isolated strategy —
  including for an executable file, a symlink, and a file deletion.
"""

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPTS_DIR = (
    Path(__file__).parent.parent / "nodes" / "optimize" / "scripts"
)

# A copy of the artalized demo's sandbox seeder, so the pack's scripts are exercised against
# the same history the demo workspace is seeded with.
_SEED_SCRIPT = Path(__file__).resolve().parent / "fixtures" / "seed_git_sandbox.py"


def _load_seeder():
    """Import the sandbox seeder by path (tests/fixtures is not a package)."""
    spec = importlib.util.spec_from_file_location("seed_git_sandbox", _SEED_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

# Fixed optimization plan produced by the agent substitute:
# 4 source commits grouped into 2 semantic conventional commits.
_PLAN = json.dumps(
    {
        "groups": [
            {
                "message": "feat(auth): add login form with validation",
                "files": ["ui.py", "auth.py", "auth_helper.py"],
            },
            {
                "message": "feat(db): add database schema with migrations",
                "files": ["db.py", "db_migration.py"],
            },
        ]
    }
)


def _run(cmd, cwd, input_text=None, env=None, check=True):
    result = subprocess.run(
        cmd,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        env=env or os.environ.copy(),
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"Command {cmd!r} failed (rc={result.returncode}):\n"
            f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}"
        )
    return result


def _git(args, cwd, check=True):
    return _run(["git"] + args, cwd=cwd, check=check)


def _script(name):
    return str(_SCRIPTS_DIR / name)


def _state_path(local: Path) -> Path:
    """Shared optimize.state path — anchored to the common git dir."""
    return local / ".git" / "optimize.state"


def _build_feature_branch(local: Path):
    """Create the 4-commit ``feature-e2e`` branch used by the happy path."""
    feature = "feature-e2e"
    _git(["checkout", "-b", feature], cwd=local)

    (local / "ui.py").write_text("def login_form(): pass")
    _git(["add", "ui.py"], cwd=local)
    _git(["commit", "-m", "add auth login form"], cwd=local)

    (local / "db.py").write_text("def create_schema(): pass")
    _git(["add", "db.py"], cwd=local)
    _git(["commit", "-m", "add database schema"], cwd=local)

    (local / "auth.py").write_text("def validate(): pass")
    (local / "auth_helper.py").write_text("def helper(): pass")
    _git(["add", "auth.py", "auth_helper.py"], cwd=local)
    _git(["commit", "-m", "fix login validation"], cwd=local)

    (local / "db_migration.py").write_text("def migrate(): pass")
    _git(["add", "db_migration.py"], cwd=local)
    _git(["commit", "-m", "add migration scripts"], cwd=local)
    return feature


# A dedicated plan/fixture pair for the tree-hash-equality coverage. The
# plumbing path has to carry an executable bit, a symlink, and a deletion
# across explicitly (`--cacheinfo <mode>`, `--force-remove`); the
# worktree-isolated path gets all three for free from `git add`/the working
# tree. A fixture without them lets a broken plumbing implementation pass
# tree-hash equality, which would make the comparison worthless. Kept separate
# from `_build_feature_branch` / `_PLAN` so the four pre-existing
# worktree-isolated tests keep their current inputs unchanged.
_SPECIAL_PLAN = json.dumps(
    {
        "groups": [
            {
                "message": "feat(tooling): add executable script and symlink",
                "files": ["run.sh", "link-to-run.sh"],
            },
            {
                "message": "chore(cleanup): remove legacy file",
                "files": ["legacy.txt"],
            },
        ]
    }
)


def _build_special_repo(base_dir: Path):
    """Build an independent local repo (with origin) whose feature branch
    exercises the three plumbing hazards: an executable file, a symlink, and a
    file deleted relative to target. Returns (local_dir, feature_branch, env).

    ``legacy.txt`` is added to master (the target) BEFORE the feature branch is
    cut and then removed on the feature branch, so the group that removes it
    triggers a real `--force-remove` against a path the rewrite base
    (initially the target tree) still carries — not a file that never existed
    in either tree, which would exercise no deletion logic at all.
    """
    base_dir.mkdir(parents=True, exist_ok=True)
    remote = base_dir / "remote.git"
    local = base_dir / "local"

    remote.mkdir()
    _git(["init", "--bare", str(remote)], cwd=base_dir)

    local.mkdir()
    _git(["init", str(local)], cwd=base_dir)
    _git(["config", "user.email", "test@test.com"], cwd=local)
    _git(["config", "user.name", "Test User"], cwd=local)
    _git(["remote", "add", "origin", str(remote)], cwd=local)

    (local / "readme.txt").write_text("initial")
    (local / "legacy.txt").write_text("legacy content")
    _git(["add", "readme.txt", "legacy.txt"], cwd=local)
    _git(["commit", "-m", "chore: initial commit"], cwd=local)
    _git(["branch", "-M", "master"], cwd=local)
    _git(["push", "-u", "origin", "master"], cwd=local)

    feature = "feature-special"
    _git(["checkout", "-b", feature], cwd=local)

    script = local / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    os.chmod(script, 0o755)
    _git(["add", "run.sh"], cwd=local)
    _git(["commit", "-m", "feat(tooling): add executable run script"], cwd=local)

    link = local / "link-to-run.sh"
    os.symlink("run.sh", link)
    _git(["add", "link-to-run.sh"], cwd=local)
    _git(["commit", "-m", "feat(tooling): add symlink to run script"], cwd=local)

    _git(["rm", "legacy.txt"], cwd=local)
    _git(["commit", "-m", "chore(cleanup): remove legacy file"], cwd=local)

    _git(["push", "-u", "origin", feature], cwd=local)
    return local, feature, _commit_env()


def _commit_env():
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@test.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@test.com",
        }
    )
    return env


@pytest.fixture()
def git_repo(tmp_path):
    """Local repo WITH a bare ``origin`` remote and a 4-commit feature branch.

    Returns (local_dir, feature_branch, script_env). The caller is left on the
    feature branch.
    """
    remote = tmp_path / "remote.git"
    local = tmp_path / "local"

    remote.mkdir()
    _git(["init", "--bare", str(remote)], cwd=tmp_path)

    local.mkdir()
    _git(["init", str(local)], cwd=tmp_path)
    _git(["config", "user.email", "test@test.com"], cwd=local)
    _git(["config", "user.name", "Test User"], cwd=local)
    _git(["remote", "add", "origin", str(remote)], cwd=local)

    (local / "readme.txt").write_text("initial")
    _git(["add", "readme.txt"], cwd=local)
    _git(["commit", "-m", "chore: initial commit"], cwd=local)
    _git(["branch", "-M", "master"], cwd=local)
    _git(["push", "-u", "origin", "master"], cwd=local)

    feature = _build_feature_branch(local)
    _git(["push", "-u", "origin", feature], cwd=local)

    return local, feature, _commit_env()


@pytest.fixture()
def git_repo_no_origin(tmp_path):
    """Local-only repo with NO remote at all.

    Mirrors the demo sandbox: a ``master`` mainline branch plus a 4-commit
    ``feature-e2e`` branch, no ``origin``. Returns (local_dir, feature, env).
    """
    local = tmp_path / "local-no-origin"
    local.mkdir()
    _git(["init", str(local)], cwd=tmp_path)
    _git(["config", "user.email", "test@test.com"], cwd=local)
    _git(["config", "user.name", "Test User"], cwd=local)

    (local / "readme.txt").write_text("initial")
    _git(["add", "readme.txt"], cwd=local)
    _git(["commit", "-m", "chore: initial commit"], cwd=local)
    _git(["branch", "-M", "master"], cwd=local)

    feature = _build_feature_branch(local)
    return local, feature, _commit_env()


def _run_rewrite_with_plan(local, env, source_branch, plan, strategy="", target_branch=""):
    """Drive check → create → capture → reset → execute → validate → verify →
    apply → cleanup → summarize with an explicit plan. Returns the summarize
    stage result (the terminal node, whose stdout is the human-readable run
    summary). `strategy` is placed into the JSON payload handed to
    check-preconditions.sh (empty string means "setting absent")."""
    payload = json.dumps(
        {
            "source_branch": source_branch,
            "target_branch": target_branch,
            "mode": "default",
            "strategy": strategy,
        }
    )
    _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env)
    _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)
    _run(["bash", _script("capture-pre-tree.sh")], cwd=local, input_text="", env=env)
    _run(["bash", _script("reset-to-target.sh")], cwd=local, input_text=plan, env=env)
    exec_result = _run(["bash", _script("execute-plan.sh")], cwd=local, input_text=plan, env=env)
    _run(["bash", _script("validate-commits.sh")], cwd=local, input_text=exec_result.stdout, env=env)
    _run(["bash", _script("verify-tree-integrity.sh")], cwd=local, input_text="{}", env=env)
    _run(["bash", _script("apply-to-working.sh")], cwd=local, input_text="{}", env=env)
    _run(["bash", _script("cleanup-side-branch.sh")], cwd=local, input_text="{}", env=env)
    return _run(["bash", _script("summarize.sh")], cwd=local, input_text="{}", env=env)


def _run_full_rewrite(local, env, source_branch, target_branch="", strategy=""):
    """Drive the fixed two-group `_PLAN` through `_run_rewrite_with_plan`.
    Every pre-existing call site omits `strategy`, which keeps the four
    pre-existing worktree-isolated tests running through the same code path
    they ran through before the lightweight strategy existed (an empty strategy
    is the "setting absent" case check-preconditions.sh silently defaults to
    worktree-isolated)."""
    return _run_rewrite_with_plan(
        local, env, source_branch, _PLAN, strategy=strategy, target_branch=target_branch
    )


class TestGitOptimizeWorktreeIsolation:
    """The rewrite runs in a scratch worktree and never mutates the
    caller's tree; a missing ``origin`` is tolerated."""

    def test_full_rewrite_leaves_caller_tree_untouched(self, git_repo):
        """Happy path: caller stands on an UNRELATED branch; the source branch
        is optimized in a scratch worktree and the caller's tree/HEAD never
        change."""
        local, feature, env = git_repo

        # Caller stands on master — a different branch than the one optimized.
        _git(["checkout", "master"], cwd=local)
        caller_head_before = _git(["rev-parse", "HEAD"], cwd=local).stdout.strip()
        source_tip_before = _git(["rev-parse", feature], cwd=local).stdout.strip()

        _run_full_rewrite(local, env, source_branch=feature)

        # The caller's branch and HEAD are unchanged.
        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == "master"
        assert _git(["rev-parse", "HEAD"], cwd=local).stdout.strip() == caller_head_before
        assert _git(["status", "--porcelain"], cwd=local).stdout == ""

        # The source branch advanced to the optimized (2-commit) history.
        source_tip_after = _git(["rev-parse", feature], cwd=local).stdout.strip()
        assert source_tip_after != source_tip_before
        log = _git(
            ["log", "master..%s" % feature, "--pretty=format:%s"], cwd=local
        ).stdout.strip().splitlines()
        assert log == [
            "feat(db): add database schema with migrations",
            "feat(auth): add login form with validation",
        ]

        # The scratch worktree and temp branch are cleaned up.
        assert not _git(["branch", "--list", f"{feature}-optimize"], cwd=local).stdout.strip()
        worktrees = _git(["worktree", "list"], cwd=local).stdout
        assert f"{feature}-optimize" not in worktrees
        assert not _state_path(local).exists()

    def test_summarize_emits_human_readable_result(self, git_repo):
        """The terminal summarize node reports source/target/mode, the
        history count before -> after, tree-integrity confirmation, the new commit
        list, and the next-step force-push — and consumes the run state file."""
        local, feature, env = git_repo
        _git(["checkout", "master"], cwd=local)

        summary = _run_full_rewrite(local, env, source_branch=feature).stdout

        assert "optimization applied" in summary
        assert feature in summary  # the source branch is named
        # The feature branch is 4 commits ahead of master; the fixed plan groups
        # them into 2 conventional commits.
        assert "4 commits -> 2 commits" in summary
        assert "verified identical" in summary  # tree-integrity confirmation
        assert "feat(auth): add login form with validation" in summary
        assert "feat(db): add database schema with migrations" in summary
        assert f"git push --force-with-lease origin refs/heads/{feature}" in summary
        # The terminal node consumed the shared run-state file.
        assert not _state_path(local).exists()

    def test_full_rewrite_works_without_origin(self, git_repo_no_origin):
        """The full rewrite completes against a repo with NO remote, falling
        back to the local target branch."""
        local, feature, env = git_repo_no_origin
        assert _git(["remote"], cwd=local).stdout.strip() == ""

        _git(["checkout", "master"], cwd=local)
        source_tip_before = _git(["rev-parse", feature], cwd=local).stdout.strip()

        _run_full_rewrite(local, env, source_branch=feature, target_branch="master")

        source_tip_after = _git(["rev-parse", feature], cwd=local).stdout.strip()
        assert source_tip_after != source_tip_before
        log = _git(
            ["log", "master..%s" % feature, "--pretty=format:%s"], cwd=local
        ).stdout.strip().splitlines()
        assert len(log) == 2

    def test_full_rewrite_when_caller_stands_on_source(self, git_repo):
        """Optimizing the branch the caller is currently standing on is allowed:
        the rewrite still runs in a scratch worktree and apply moves the
        caller's branch to the (content-identical) optimized history without
        changing any working-tree file."""
        local, feature, env = git_repo
        # git_repo leaves the caller on `feature` (the source branch).
        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == feature
        (local / "untracked-keepme.txt").write_text("local scratch")
        source_tip_before = _git(["rev-parse", feature], cwd=local).stdout.strip()

        _run_full_rewrite(local, env, source_branch=feature)

        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == feature
        source_tip_after = _git(["rev-parse", feature], cwd=local).stdout.strip()
        assert source_tip_after != source_tip_before
        log = _git(
            ["log", "master..%s" % feature, "--pretty=format:%s"], cwd=local
        ).stdout.strip().splitlines()
        assert len(log) == 2
        # The reset is content-preserving: tracked files match the optimized
        # tree and the untracked local file is left in place.
        assert (local / "untracked-keepme.txt").read_text() == "local scratch"
        assert not _git(["branch", "--list", f"{feature}-optimize"], cwd=local).stdout.strip()

    def test_source_branch_checked_out_elsewhere_is_refused(self, git_repo):
        """check-preconditions refuses when the source branch is checked out in
        another worktree."""
        local, feature, env = git_repo
        _git(["checkout", "master"], cwd=local)

        # Put the feature branch into a separate linked worktree.
        other_wt = local.parent / "other-wt"
        _git(["worktree", "add", str(other_wt), feature], cwd=local)

        result = _run(
            ["bash", _script("check-preconditions.sh")],
            cwd=local,
            input_text=json.dumps(
                {"source_branch": feature, "target_branch": "", "mode": "default"}
            ),
            env=env,
            check=False,
        )
        assert result.returncode != 0
        assert "checked out in another worktree" in result.stderr

    def test_preconditions_does_not_switch_caller_branch(self, git_repo):
        """check-preconditions resolves the source branch by ref and leaves
        the caller standing where they were."""
        local, feature, env = git_repo
        _git(["checkout", "master"], cwd=local)

        result = _run(
            ["bash", _script("check-preconditions.sh")],
            cwd=local,
            input_text=json.dumps(
                {"source_branch": feature, "target_branch": "", "mode": "default"}
            ),
            env=env,
        )
        assert result.returncode == 0
        # The caller is STILL on master — the source branch was not checked out.
        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == "master"
        state = _state_path(local).read_text()
        assert f"SOURCE_BRANCH={feature}" in state


class TestGitOptimizeFailureModes:
    """Per-script failure-mode tests the happy path does not reach."""

    def test_tree_integrity_check_catches_mismatch(self, git_repo):
        """verify-tree-integrity exits non-zero and preserves the scratch
        worktree + side branch on tree mismatch."""
        local, feature, env = git_repo

        payload = json.dumps(
            {"source_branch": feature, "target_branch": "", "mode": "default"}
        )
        _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env)
        _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)
        _run(["bash", _script("capture-pre-tree.sh")], cwd=local, input_text="", env=env)
        _run(["bash", _script("reset-to-target.sh")], cwd=local, input_text=_PLAN, env=env)
        exec_result = _run(["bash", _script("execute-plan.sh")], cwd=local, input_text=_PLAN, env=env)
        _run(["bash", _script("validate-commits.sh")], cwd=local, input_text=exec_result.stdout, env=env)

        # Tamper inside the scratch worktree to corrupt the tree hash.
        state = _state_path(local).read_text()
        worktree_dir = [
            line.split("=", 1)[1]
            for line in state.splitlines()
            if line.startswith("WORKTREE_DIR=")
        ][0]
        wt = Path(worktree_dir)
        (wt / "tamper.txt").write_text("injected")
        _git(["add", "tamper.txt"], cwd=wt)
        _git(["commit", "-m", "chore: tamper"], cwd=wt)

        result = _run(
            ["bash", _script("verify-tree-integrity.sh")],
            cwd=local,
            input_text="{}",
            env=env,
            check=False,
        )
        assert result.returncode != 0, "Expected non-zero exit when tree hash mismatches"
        assert _git(
            ["branch", "--list", f"{feature}-optimize"], cwd=local
        ).stdout.strip(), "Side branch must be preserved after tree hash mismatch"

    def test_2pass_mode_accepted_by_preconditions(self, git_repo):
        """check-preconditions accepts '2-pass' mode and stores it in the state file."""
        local, feature, env = git_repo

        result = _run(
            ["bash", _script("check-preconditions.sh")],
            cwd=local,
            input_text=json.dumps(
                {"source_branch": feature, "target_branch": "", "mode": "2-pass"}
            ),
            env=env,
        )
        assert result.returncode == 0
        assert "MODE=2-pass" in _state_path(local).read_text()

    def test_missing_source_branch_input_fails_clearly(self, git_repo):
        """A source_branch that does not exist fails the precondition cleanly."""
        local, feature, env = git_repo

        result = _run(
            ["bash", _script("check-preconditions.sh")],
            cwd=local,
            input_text=json.dumps(
                {"source_branch": "no-such-branch", "target_branch": "", "mode": "default"}
            ),
            env=env,
            check=False,
        )
        assert result.returncode != 0
        assert "does not exist" in result.stderr

    def test_create_side_branch_reclaims_stale_leftover(self, git_repo):
        """A leftover scratch worktree + `<source>-optimize` branch from a
        prior failed run is reclaimed (discarded) so create-side-branch
        proceeds instead of bricking every subsequent run with 'already
        exists'."""
        local, feature, env = git_repo

        payload = json.dumps(
            {"source_branch": feature, "target_branch": "", "mode": "default"}
        )
        _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env)
        # First create leaves a scratch worktree + branch (as a failed run would).
        _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)
        assert _git(
            ["branch", "--list", f"{feature}-optimize"], cwd=local
        ).stdout.strip(), "precondition: leftover branch present"

        # A second create with the leftover in place must reclaim and succeed —
        # NOT fail 'already exists'.
        result = _run(
            ["bash", _script("create-side-branch.sh")],
            cwd=local,
            input_text="",
            env=env,
            check=False,
        )
        assert result.returncode == 0, (
            f"create-side-branch must reclaim a stale leftover and proceed; "
            f"stderr: {result.stderr!r}"
        )
        assert "Reclaiming leftover scratch artifacts" in result.stderr
        # The fresh scratch worktree is present and on the temp branch.
        worktrees = _git(["worktree", "list"], cwd=local).stdout
        assert f"{feature}-optimize" in worktrees

    def test_full_rewrite_succeeds_after_a_prior_leftover(self, git_repo):
        """End-to-end: a leftover from a prior aborted run does not block
        a fresh full rewrite — the run reclaims and completes."""
        local, feature, env = git_repo

        # Simulate a prior run that aborted after create-side-branch: leave a
        # scratch worktree + branch behind.
        payload = json.dumps(
            {"source_branch": feature, "target_branch": "", "mode": "default"}
        )
        _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env)
        _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)

        # A fresh full run reclaims the leftover and completes.
        _run_full_rewrite(local, env, source_branch=feature)

        log = (
            _git(["log", "origin/master..%s" % feature, "--pretty=format:%s"], cwd=local)
            .stdout.strip()
            .splitlines()
        )
        assert log == [
            "feat(db): add database schema with migrations",
            "feat(auth): add login form with validation",
        ]
        assert not _git(
            ["branch", "--list", f"{feature}-optimize"], cwd=local
        ).stdout.strip(), "scratch branch cleaned up after a successful rerun"


class TestGitOptimizeLightweightStrategy:
    """The lightweight strategy rebuilds the same commits through
    git plumbing against a temporary index (no `git worktree add`, no checkout
    of the caller's tree) and moves the source branch ref to the rebuilt tip.
    Strategy selection itself (default/absent/unrecognised) is also covered
    here since it is inseparable from proving the lightweight path actually
    ran."""

    def test_lightweight_rewrite_leaves_caller_tree_untouched(self, git_repo):
        """Mirrors test_full_rewrite_leaves_caller_tree_untouched on the
        lightweight path. The source branch moves, the rewritten history is the
        two expected conventional commits, and the caller's working tree, index
        and current branch are unchanged."""
        local, feature, env = git_repo

        _git(["checkout", "master"], cwd=local)
        caller_head_before = _git(["rev-parse", "HEAD"], cwd=local).stdout.strip()
        source_tip_before = _git(["rev-parse", feature], cwd=local).stdout.strip()

        _run_full_rewrite(local, env, source_branch=feature, strategy="lightweight")

        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == "master"
        assert _git(["rev-parse", "HEAD"], cwd=local).stdout.strip() == caller_head_before
        assert _git(["status", "--porcelain"], cwd=local).stdout == ""

        source_tip_after = _git(["rev-parse", feature], cwd=local).stdout.strip()
        assert source_tip_after != source_tip_before
        log = _git(
            ["log", "master..%s" % feature, "--pretty=format:%s"], cwd=local
        ).stdout.strip().splitlines()
        assert log == [
            "feat(db): add database schema with migrations",
            "feat(auth): add login form with validation",
        ]

    def test_both_strategies_produce_an_identical_tree(self, tmp_path):
        """Lightweight and worktree-isolated produce a byte-identical final
        tree for the same input, including an executable file, a symlink, and a
        file deleted relative to target — this is the check that catches a lost
        executable bit, a dereferenced symlink or an unapplied deletion in the
        plumbing path."""
        worktree_local, worktree_feature, worktree_env = _build_special_repo(
            tmp_path / "worktree-repo"
        )
        _run_rewrite_with_plan(
            worktree_local,
            worktree_env,
            worktree_feature,
            _SPECIAL_PLAN,
            strategy="worktree-isolated",
        )
        worktree_tree = _git(
            ["rev-parse", "%s^{tree}" % worktree_feature], cwd=worktree_local
        ).stdout.strip()

        lightweight_local, lightweight_feature, lightweight_env = _build_special_repo(
            tmp_path / "lightweight-repo"
        )
        _run_rewrite_with_plan(
            lightweight_local,
            lightweight_env,
            lightweight_feature,
            _SPECIAL_PLAN,
            strategy="lightweight",
        )
        lightweight_tree = _git(
            ["rev-parse", "%s^{tree}" % lightweight_feature], cwd=lightweight_local
        ).stdout.strip()

        assert worktree_tree == lightweight_tree

    def test_absent_strategy_defaults_to_worktree_isolated(self, git_repo):
        """An absent `strategy` setting silently falls back to
        worktree-isolated — no warning, since an unconfigured workspace is
        normal, not an error — and a run driven with it actually creates the
        scratch worktree."""
        local, feature, env = git_repo

        payload = json.dumps(
            {"source_branch": feature, "target_branch": "", "mode": "default", "strategy": ""}
        )
        result = _run(
            ["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env
        )
        assert "WARNING" not in result.stderr
        assert "STRATEGY=worktree-isolated" in _state_path(local).read_text()

        _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)
        state = _state_path(local).read_text()
        assert "WORKTREE_DIR=" in state
        worktree_dir = [
            line.split("=", 1)[1]
            for line in state.splitlines()
            if line.startswith("WORKTREE_DIR=")
        ][0]
        assert Path(worktree_dir).exists()

    def test_unrecognised_strategy_warns_and_falls_back(self, git_repo):
        """An unrecognised strategy value warns on stderr, naming the rejected
        value, and falls back to worktree-isolated rather than aborting —
        contrast with an invalid `mode`, which still hard-fails. The asymmetry
        is deliberate (strategy is a performance-equivalent execution path with
        a safe fallback; mode is a rewrite semantic the caller explicitly asked
        for) and is pinned here, not left to drift."""
        local, feature, env = git_repo

        payload = json.dumps(
            {"source_branch": feature, "target_branch": "", "mode": "default", "strategy": "banana"}
        )
        result = _run(
            ["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env
        )
        assert result.returncode == 0
        assert "STRATEGY=worktree-isolated" in _state_path(local).read_text()
        assert "unrecognised strategy 'banana'" in result.stderr

        invalid_mode_result = _run(
            ["bash", _script("check-preconditions.sh")],
            cwd=local,
            input_text=json.dumps(
                {"source_branch": feature, "target_branch": "", "mode": "not-a-real-mode"}
            ),
            env=env,
            check=False,
        )
        assert invalid_mode_result.returncode != 0

    def test_lightweight_tree_integrity_check_catches_mismatch(self, git_repo):
        """Mirrors test_tree_integrity_check_catches_mismatch on the
        lightweight path. There is no scratch worktree to tamper with, so the
        mismatch is forced by corrupting the captured PRE_TREE directly;
        verify-tree-integrity still exits non-zero, reports both hashes, and
        the source branch is left at its original sha (apply never runs)."""
        local, feature, env = git_repo
        source_tip_before = _git(["rev-parse", feature], cwd=local).stdout.strip()

        payload = json.dumps(
            {"source_branch": feature, "target_branch": "", "mode": "default", "strategy": "lightweight"}
        )
        _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env)
        _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)
        _run(["bash", _script("capture-pre-tree.sh")], cwd=local, input_text="", env=env)
        _run(["bash", _script("reset-to-target.sh")], cwd=local, input_text=_PLAN, env=env)
        exec_result = _run(["bash", _script("execute-plan.sh")], cwd=local, input_text=_PLAN, env=env)
        _run(["bash", _script("validate-commits.sh")], cwd=local, input_text=exec_result.stdout, env=env)

        state_before = _state_path(local).read_text()
        rebuilt_head = [
            line.split("=", 1)[1]
            for line in state_before.splitlines()
            if line.startswith("REBUILT_HEAD=")
        ][-1]
        expected_current_tree = _git(
            ["rev-parse", "%s^{tree}" % rebuilt_head], cwd=local
        ).stdout.strip()

        corrupted_pre_tree = "0" * 40
        corrupted_state = "\n".join(
            line if not line.startswith("PRE_TREE=") else f"PRE_TREE={corrupted_pre_tree}"
            for line in state_before.splitlines()
        )
        _state_path(local).write_text(corrupted_state + "\n")

        result = _run(
            ["bash", _script("verify-tree-integrity.sh")],
            cwd=local,
            input_text="{}",
            env=env,
            check=False,
        )
        assert result.returncode != 0, "Expected non-zero exit when tree hash mismatches"
        assert corrupted_pre_tree in result.stderr
        assert expected_current_tree in result.stderr

        source_tip_after = _git(["rev-parse", feature], cwd=local).stdout.strip()
        assert source_tip_after == source_tip_before, "apply-to-working must never run past the gate"

    def test_lightweight_source_branch_checked_out_elsewhere_is_refused(self, git_repo):
        """Mirrors test_source_branch_checked_out_elsewhere_is_refused
        with strategy='lightweight' — the checked-out-elsewhere guard lives in
        check-preconditions.sh and is strategy-independent, so a second linked
        worktree holding the source branch is refused identically."""
        local, feature, env = git_repo
        _git(["checkout", "master"], cwd=local)

        other_wt = local.parent / "other-wt-lightweight"
        _git(["worktree", "add", str(other_wt), feature], cwd=local)

        result = _run(
            ["bash", _script("check-preconditions.sh")],
            cwd=local,
            input_text=json.dumps(
                {
                    "source_branch": feature,
                    "target_branch": "",
                    "mode": "default",
                    "strategy": "lightweight",
                }
            ),
            env=env,
            check=False,
        )
        assert result.returncode != 0
        assert "checked out in another worktree" in result.stderr

    def test_lightweight_materializes_no_working_copy(self, git_repo):
        """No `git worktree list` entry, no new entry under the
        common git dir's `optimize-worktrees/`, no `<source>-optimize` branch
        at any point during the run (checked right after create-side-branch,
        not only at the end — a create-then-delete would pass an
        end-state-only assertion), and the temp index file does not survive
        the run."""
        local, feature, env = git_repo
        _git(["checkout", "master"], cwd=local)

        worktrees_before = _git(["worktree", "list", "--porcelain"], cwd=local).stdout
        common_dir = Path(
            _git(
                ["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=local
            ).stdout.strip()
        )
        optimize_worktrees_dir = common_dir / "optimize-worktrees"
        entries_before = (
            set(optimize_worktrees_dir.iterdir()) if optimize_worktrees_dir.exists() else set()
        )

        payload = json.dumps(
            {"source_branch": feature, "target_branch": "", "mode": "default", "strategy": "lightweight"}
        )
        _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env)
        _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)

        assert not _git(
            ["branch", "--list", f"{feature}-optimize"], cwd=local
        ).stdout.strip(), "no side branch must exist even mid-run"

        _run(["bash", _script("capture-pre-tree.sh")], cwd=local, input_text="", env=env)
        _run(["bash", _script("reset-to-target.sh")], cwd=local, input_text=_PLAN, env=env)
        exec_result = _run(["bash", _script("execute-plan.sh")], cwd=local, input_text=_PLAN, env=env)
        _run(["bash", _script("validate-commits.sh")], cwd=local, input_text=exec_result.stdout, env=env)
        _run(["bash", _script("verify-tree-integrity.sh")], cwd=local, input_text="{}", env=env)
        _run(["bash", _script("apply-to-working.sh")], cwd=local, input_text="{}", env=env)
        _run(["bash", _script("cleanup-side-branch.sh")], cwd=local, input_text="{}", env=env)
        _run(["bash", _script("summarize.sh")], cwd=local, input_text="{}", env=env)

        assert _git(["worktree", "list", "--porcelain"], cwd=local).stdout == worktrees_before
        entries_after = (
            set(optimize_worktrees_dir.iterdir()) if optimize_worktrees_dir.exists() else set()
        )
        assert entries_after == entries_before
        assert not _git(["branch", "--list", f"{feature}-optimize"], cwd=local).stdout.strip()
        assert not (common_dir / "optimize-index.tmp").exists()

    def test_lightweight_moves_source_branch_ref_to_rebuilt_tip(self, git_repo):
        """The source branch's sha after the run equals the REBUILT_HEAD
        recorded in the state file just before apply-to-working ran."""
        local, feature, env = git_repo
        _git(["checkout", "master"], cwd=local)

        payload = json.dumps(
            {"source_branch": feature, "target_branch": "", "mode": "default", "strategy": "lightweight"}
        )
        _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env)
        _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)
        _run(["bash", _script("capture-pre-tree.sh")], cwd=local, input_text="", env=env)
        _run(["bash", _script("reset-to-target.sh")], cwd=local, input_text=_PLAN, env=env)
        exec_result = _run(["bash", _script("execute-plan.sh")], cwd=local, input_text=_PLAN, env=env)
        _run(["bash", _script("validate-commits.sh")], cwd=local, input_text=exec_result.stdout, env=env)
        _run(["bash", _script("verify-tree-integrity.sh")], cwd=local, input_text="{}", env=env)

        rebuilt_head_before_apply = [
            line.split("=", 1)[1]
            for line in _state_path(local).read_text().splitlines()
            if line.startswith("REBUILT_HEAD=")
        ][-1]

        _run(["bash", _script("apply-to-working.sh")], cwd=local, input_text="{}", env=env)

        source_tip_after = _git(["rev-parse", feature], cwd=local).stdout.strip()
        assert source_tip_after == rebuilt_head_before_apply

    def test_lightweight_rewrite_works_without_origin(self, git_repo_no_origin):
        """Mirrors test_full_rewrite_works_without_origin — the
        lightweight rewrite completes against a repo with NO remote, falling
        back to the local target branch."""
        local, feature, env = git_repo_no_origin
        assert _git(["remote"], cwd=local).stdout.strip() == ""

        _git(["checkout", "master"], cwd=local)
        source_tip_before = _git(["rev-parse", feature], cwd=local).stdout.strip()

        _run_full_rewrite(
            local, env, source_branch=feature, target_branch="master", strategy="lightweight"
        )

        source_tip_after = _git(["rev-parse", feature], cwd=local).stdout.strip()
        assert source_tip_after != source_tip_before
        log = _git(
            ["log", "master..%s" % feature, "--pretty=format:%s"], cwd=local
        ).stdout.strip().splitlines()
        assert len(log) == 2

    def test_lightweight_rewrite_when_caller_stands_on_source(self, git_repo):
        """Mirrors test_full_rewrite_when_caller_stands_on_source
        — the apply path for a checked-out source branch works on the lightweight
        strategy too, leaving working-tree content unchanged."""
        local, feature, env = git_repo
        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == feature
        (local / "untracked-keepme.txt").write_text("local scratch")
        source_tip_before = _git(["rev-parse", feature], cwd=local).stdout.strip()

        _run_full_rewrite(local, env, source_branch=feature, strategy="lightweight")

        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == feature
        source_tip_after = _git(["rev-parse", feature], cwd=local).stdout.strip()
        assert source_tip_after != source_tip_before
        log = _git(
            ["log", "master..%s" % feature, "--pretty=format:%s"], cwd=local
        ).stdout.strip().splitlines()
        assert len(log) == 2
        assert (local / "untracked-keepme.txt").read_text() == "local scratch"
        assert not _git(["branch", "--list", f"{feature}-optimize"], cwd=local).stdout.strip()



class TestOptimizePlanHandover:
    """What the agent is told, and what happens to the plan it hands back."""

    @staticmethod
    def _capture(local, env, source, **payload):
        values = json.dumps({"source_branch": source, **payload})
        _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=values, env=env)
        _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)
        captured = _run(["bash", _script("capture-pre-tree.sh")], cwd=local, input_text="", env=env)
        return json.loads(captured.stdout)

    def test_the_agent_is_told_the_branches_the_mode_and_the_base(self, git_repo):
        local, feature, env = git_repo
        context = self._capture(local, env, feature, mode="2-pass")
        assert context == {
            "source_branch": feature,
            "target_branch": "master",
            "mode": "2-pass",
            "source_ref": context["source_ref"],
            "base_commit": _git(["rev-parse", "master"], cwd=local).stdout.strip(),
            "pre_tree": _git(["rev-parse", f"{feature}^{{tree}}"], cwd=local).stdout.strip(),
        }
        resolved = _git(["rev-parse", context["source_ref"]], cwd=local).stdout
        assert resolved == _git(["rev-parse", feature], cwd=local).stdout

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_a_missing_plan_fails_with_a_message(self, git_repo, strategy):
        local, feature, env = git_repo
        self._capture(local, env, feature, strategy=strategy)
        _run(["bash", _script("reset-to-target.sh")], cwd=local, input_text="", env=env)
        result = _run(
            ["bash", _script("execute-plan.sh")],
            cwd=local,
            input_text="The plan is recorded.",
            env=env,
            check=False,
        )
        assert result.returncode != 0
        assert "does not contain a valid plan JSON" in result.stderr

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_work_the_target_gained_meanwhile_is_not_undone(self, git_repo, strategy):
        """The new commits hold only what the branch changed, not the target's newer work."""
        local, feature, env = git_repo
        _git(["checkout", "master"], cwd=local)
        (local / "newer.txt").write_text("made on the target\n")
        _git(["add", "newer.txt"], cwd=local)
        _git(["commit", "-m", "feat: newer work"], cwd=local)
        _git(["push", "origin", "master"], cwd=local)

        _run_full_rewrite(local, env, feature, strategy=strategy)

        touched = _git(["log", "--name-only", "--format=", f"master..{feature}"], cwd=local).stdout
        assert "newer.txt" not in touched
        _git(["merge", "--no-edit", feature], cwd=local)
        assert (local / "newer.txt").exists()

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_a_branch_name_is_never_run_as_a_command(self, git_repo, strategy):
        local, feature, env = git_repo
        hostile = "topic/$(touch${IFS}owned)"
        _git(["branch", hostile, feature], cwd=local)
        _run_full_rewrite(local, env, hostile, strategy=strategy)
        assert not list(local.rglob("owned"))
        subjects = _git(["log", "--format=%s", f"master..{hostile}"], cwd=local).stdout.splitlines()
        assert len(subjects) == 2


class TestDemoSandboxSeeder:
    """The demo sandbox must carry optimizable history so the optimize pipeline
    can run end-to-end. The committed seeder builds feature/payments several
    messy commits ahead of develop in a local-only (no-origin) repo."""

    # Plan the agent_analyze_plan node would emit for the seeded messy history:
    # the six fixup-style commits squash into two clean Conventional Commits.
    _SEED_PLAN = json.dumps(
        {
            "groups": [
                {
                    "message": "feat(payments): add charge and refund handling",
                    "files": ["payments.py", "refund.py"],
                },
                {
                    "message": "test(payments): add charge tests",
                    "files": ["test_payments.py"],
                },
            ]
        }
    )

    def test_seeded_sandbox_has_optimizable_history(self, tmp_path):
        seeder = _load_seeder()
        ws = tmp_path / "sandbox"
        ws.mkdir()
        seeder.seed_sandbox(ws)

        env = _commit_env()
        ahead = int(
            _git(
                ["rev-list", "--count", "develop..feature/payments"], cwd=ws
            ).stdout.strip()
        )
        assert ahead == len(seeder._SOURCE_COMMITS) > 0
        # Filler branches exist but carry no optimizable history.
        for branch in ["feature/login", "hotfix/crash", "release/1.4", "main"]:
            assert _git(["branch", "--list", branch], cwd=ws).stdout.strip()
        # Local-only sandbox: no origin remote.
        assert _git(["remote"], cwd=ws).stdout.strip() == ""
        # The caller is left on develop (an unrelated branch to the source).
        assert _git(["branch", "--show-current"], cwd=ws).stdout.strip() == "develop"

    def test_seeder_is_idempotent(self, tmp_path):
        seeder = _load_seeder()
        ws = tmp_path / "sandbox"
        ws.mkdir()
        seeder.seed_sandbox(ws)
        before = _git(["rev-parse", "feature/payments"], cwd=ws).stdout.strip()
        seeder.seed_sandbox(ws)  # second run must be a no-op
        after = _git(["rev-parse", "feature/payments"], cwd=ws).stdout.strip()
        assert before == after

    def test_optimize_runs_end_to_end_on_seeded_sandbox(self, tmp_path):
        """The documented demo combo (feature/payments -> develop) optimizes the
        six messy commits into two clean ones via the full node chain."""
        seeder = _load_seeder()
        ws = tmp_path / "sandbox"
        ws.mkdir()
        seeder.seed_sandbox(ws)
        env = _commit_env()

        payload = json.dumps(
            {
                "source_branch": "feature/payments",
                "target_branch": "develop",
                "mode": "default",
            }
        )
        _run(["bash", _script("check-preconditions.sh")], cwd=ws, input_text=payload, env=env)
        _run(["bash", _script("create-side-branch.sh")], cwd=ws, input_text="", env=env)
        _run(["bash", _script("capture-pre-tree.sh")], cwd=ws, input_text="", env=env)
        _run(["bash", _script("reset-to-target.sh")], cwd=ws, input_text=self._SEED_PLAN, env=env)
        exec_result = _run(
            ["bash", _script("execute-plan.sh")], cwd=ws, input_text=self._SEED_PLAN, env=env
        )
        _run(["bash", _script("validate-commits.sh")], cwd=ws, input_text=exec_result.stdout, env=env)
        _run(["bash", _script("verify-tree-integrity.sh")], cwd=ws, input_text="{}", env=env)
        _run(["bash", _script("apply-to-working.sh")], cwd=ws, input_text="{}", env=env)
        _run(["bash", _script("cleanup-side-branch.sh")], cwd=ws, input_text="{}", env=env)
        summary = _run(["bash", _script("summarize.sh")], cwd=ws, input_text="{}", env=env).stdout

        log = (
            _git(["log", "develop..feature/payments", "--pretty=format:%s"], cwd=ws)
            .stdout.strip()
            .splitlines()
        )
        assert log == [
            "test(payments): add charge tests",
            "feat(payments): add charge and refund handling",
        ]
        # Caller untouched, scratch worktree + branch cleaned up.
        assert _git(["branch", "--show-current"], cwd=ws).stdout.strip() == "develop"
        assert not _git(
            ["branch", "--list", "feature/payments-optimize"], cwd=ws
        ).stdout.strip()
        # The terminal summarize node reports the documented demo outcome and
        # consumes the run-state file (left in place by cleanup-side-branch).
        assert "6 commits -> 2 commits" in summary
        assert "feature/payments" in summary
        assert "git push --force-with-lease origin refs/heads/feature/payments" in summary
        assert not _state_path(ws).exists()


class TestRouteApprovalScript:
    """route-approval.sh routes deterministically from .artalized/config.json.

    The approval decision is a config lookup, so it lives in a script node (not
    an agent_router node that would delegate the check to a non-deterministic LLM). The
    last stdout line is the branch key the pipeline's ``outputs.map`` routes on.
    """

    @staticmethod
    def _route(tmp_path: Path, config: object | None) -> str:
        """Run route-approval.sh with an optional config.json; return its route."""
        (tmp_path / ".artalized").mkdir(parents=True, exist_ok=True)
        if config is not None:
            (tmp_path / ".artalized" / "config.json").write_text(json.dumps(config))
        result = _run(
            ["bash", _script("route-approval.sh")],
            cwd=tmp_path,
            input_text="upstream output that must be ignored",
        )
        return result.stdout.strip().splitlines()[-1]

    def test_approval_required_true_routes_approval_needed(self, tmp_path):
        assert self._route(tmp_path, {"optimize_approval_required": True}) == (
            "approval-needed"
        )

    def test_approval_required_false_routes_auto(self, tmp_path):
        assert self._route(tmp_path, {"optimize_approval_required": False}) == "auto"

    def test_key_absent_routes_auto(self, tmp_path):
        assert self._route(tmp_path, {"mainline_branch": "master"}) == "auto"

    def test_no_config_file_routes_auto(self, tmp_path):
        assert self._route(tmp_path, None) == "auto"

    def test_malformed_config_routes_auto(self, tmp_path):
        (tmp_path / ".artalized").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".artalized" / "config.json").write_text("{ not valid json")
        result = _run(
            ["bash", _script("route-approval.sh")],
            cwd=tmp_path,
            input_text="",
        )
        assert result.stdout.strip().splitlines()[-1] == "auto"


def _run_until_apply(local, env, source_branch, strategy):
    """Drive check → create → capture → reset → execute → validate → verify and
    stop before apply-to-working.sh, where a run waits for its approval."""
    payload = json.dumps(
        {
            "source_branch": source_branch,
            "target_branch": "",
            "mode": "default",
            "strategy": strategy,
        }
    )
    _run(["bash", _script("check-preconditions.sh")], cwd=local, input_text=payload, env=env)
    _run(["bash", _script("create-side-branch.sh")], cwd=local, input_text="", env=env)
    _run(["bash", _script("capture-pre-tree.sh")], cwd=local, input_text="", env=env)
    _run(["bash", _script("reset-to-target.sh")], cwd=local, input_text=_PLAN, env=env)
    executed = _run(["bash", _script("execute-plan.sh")], cwd=local, input_text=_PLAN, env=env)
    _run(["bash", _script("validate-commits.sh")], cwd=local, input_text=executed.stdout, env=env)
    _run(["bash", _script("verify-tree-integrity.sh")], cwd=local, input_text="{}", env=env)


def _apply(local, env):
    return _run(
        ["bash", _script("apply-to-working.sh")], cwd=local, input_text="{}", env=env, check=False
    )


def _check(local, env, source_branch):
    return _run(
        ["bash", _script("check-preconditions.sh")],
        cwd=local,
        input_text=json.dumps({"source_branch": source_branch, "mode": "default"}),
        env=env,
        check=False,
    )


def _make_uncommitted_changes(local: Path) -> None:
    """Leave one change of every kind in the working tree and the index, plus a stash."""
    (local / "readme.txt").write_text("put aside\n")
    _git(["stash"], cwd=local)
    (local / ".git" / "info" / "exclude").write_text("*.log\n")
    (local / "ui.py").write_text("def login_form(): return 'not staged'\n")
    (local / "db.py").write_text("def create_schema(): return 'staged'\n")
    (local / "staged_new.py").write_text("def added(): pass\n")
    _git(["add", "db.py", "staged_new.py"], cwd=local)
    _git(["rm", "--quiet", "auth_helper.py"], cwd=local)
    (local / "untracked.txt").write_text("not tracked\n")
    (local / "ignored.log").write_text("ignored\n")


def _uncommitted_state(local: Path) -> dict:
    """Everything of the caller's that a run must leave as it found it."""
    return {
        "status": _git(["status", "--porcelain", "--ignored"], cwd=local).stdout,
        "staged": _git(["diff", "--cached"], cwd=local).stdout,
        "not staged": _git(["diff"], cwd=local).stdout,
        "untracked": (local / "untracked.txt").read_text(),
        "ignored": (local / "ignored.log").read_text(),
        "stash": _git(["stash", "list", "--format=%H"], cwd=local).stdout,
    }


def _rewritten_subjects(local: Path, feature: str) -> list[str]:
    return _git(["log", "--format=%s", f"master..{feature}"], cwd=local).stdout.splitlines()


_REWRITTEN = [
    "feat(db): add database schema with migrations",
    "feat(auth): add login form with validation",
]


def _start_operation(local: Path, feature: str, operation: str) -> None:
    """Leave *operation* open on *feature*: every one of them stops on a conflict in ui.py."""
    _git(["checkout", "-b", "other", "master"], cwd=local)
    (local / "ui.py").write_text("def login_form(): return 'other'\n")
    _git(["add", "ui.py"], cwd=local)
    _git(["commit", "-m", "other login form"], cwd=local)
    _git(["checkout", feature], cwd=local)
    commands = {
        "merge": ["merge", "other"],
        "cherry-pick": ["cherry-pick", "other"],
        "revert": ["revert", "--no-edit", f"{feature}~4"],
        "rebase": ["rebase", "other"],
    }
    if operation == "bisect":
        _git(["bisect", "start", feature, "master"], cwd=local)
        return
    if operation == "revert":
        (local / "ui.py").write_text("def login_form(): return 'changed later'\n")
        _git(["commit", "-am", "change the login form"], cwd=local)
    stopped = _git(commands[operation], cwd=local, check=False)
    assert stopped.returncode != 0, f"the {operation} was expected to stop on a conflict"


class TestOptimizeKeepsUncommittedWork:
    """A run moves the branch and nothing else: what the caller has not committed stays."""

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_uncommitted_changes_survive_optimizing_the_checked_out_branch(
        self, git_repo, strategy
    ):
        local, feature, env = git_repo
        _make_uncommitted_changes(local)
        before = _uncommitted_state(local)

        _run_full_rewrite(local, env, source_branch=feature, strategy=strategy)

        assert _uncommitted_state(local) == before
        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == feature
        assert _rewritten_subjects(local, feature) == _REWRITTEN

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_changes_made_while_the_run_waits_survive(self, git_repo, strategy):
        local, feature, env = git_repo
        _run_until_apply(local, env, feature, strategy)
        _make_uncommitted_changes(local)
        before = _uncommitted_state(local)

        applied = _apply(local, env)

        assert applied.returncode == 0, applied.stderr
        assert _uncommitted_state(local) == before
        assert _rewritten_subjects(local, feature) == _REWRITTEN

    @pytest.mark.parametrize("operation", ["merge", "cherry-pick", "revert", "rebase", "bisect"])
    def test_an_operation_in_progress_stops_the_run_before_anything_changes(
        self, git_repo, operation
    ):
        local, feature, env = git_repo
        _start_operation(local, feature, operation)
        tip = _git(["rev-parse", feature], cwd=local).stdout
        status = _git(["status"], cwd=local).stdout

        result = _run(
            ["bash", _script("check-preconditions.sh")],
            cwd=local,
            input_text=json.dumps({"source_branch": feature, "mode": "default"}),
            env=env,
            check=False,
        )

        assert result.returncode != 0
        assert f"a {operation} is in progress on '{feature}'" in result.stderr
        assert "Finish or abort it, then run optimize again." in result.stderr
        assert "Your branch and your files are unchanged." in result.stderr
        assert not _state_path(local).exists()
        assert _git(["rev-parse", feature], cwd=local).stdout == tip
        assert _git(["status"], cwd=local).stdout == status

    def test_an_operation_on_another_branch_does_not_stop_the_run(self, git_repo):
        local, feature, env = git_repo
        _start_operation(local, feature, "merge")
        _git(["merge", "--abort"], cwd=local)
        _git(["checkout", "other"], cwd=local)
        assert _git(["merge", feature], cwd=local, check=False).returncode != 0

        _run_until_apply(local, env, feature, "lightweight")
        applied = _apply(local, env)

        assert applied.returncode == 0, applied.stderr
        assert _rewritten_subjects(local, feature) == _REWRITTEN
        assert (local / ".git" / "MERGE_HEAD").exists()

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_an_operation_started_during_the_run_stops_the_apply(self, git_repo, strategy):
        local, feature, env = git_repo
        _run_until_apply(local, env, feature, strategy)
        _start_operation(local, feature, "merge")
        (local / "ui.py").write_text("def login_form(): return 'resolved by hand'\n")
        tip = _git(["rev-parse", feature], cwd=local).stdout

        applied = _apply(local, env)

        assert applied.returncode != 0
        assert f"a merge is in progress on '{feature}'" in applied.stderr
        assert "Your branch and your files are unchanged." in applied.stderr
        assert (local / ".git" / "MERGE_HEAD").exists()
        assert (local / "ui.py").read_text() == "def login_form(): return 'resolved by hand'\n"
        assert _git(["rev-parse", feature], cwd=local).stdout == tip

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_a_commit_made_during_the_run_stops_the_apply(self, git_repo, strategy):
        local, feature, env = git_repo
        _run_until_apply(local, env, feature, strategy)
        (local / "late.py").write_text("def late(): pass\n")
        _git(["add", "late.py"], cwd=local)
        _git(["commit", "-m", "late work"], cwd=local)
        tip = _git(["rev-parse", feature], cwd=local).stdout

        applied = _apply(local, env)

        assert applied.returncode != 0
        assert f"'{feature}' moved while optimize ran" in applied.stderr
        assert "Run optimize again." in applied.stderr
        assert _git(["rev-parse", feature], cwd=local).stdout == tip
        assert (local / "late.py").exists()

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_switching_branches_during_the_run_leaves_the_other_branch_alone(
        self, git_repo, strategy
    ):
        local, feature, env = git_repo
        _run_until_apply(local, env, feature, strategy)
        _git(["checkout", "master"], cwd=local)
        (local / "readme.txt").write_text("changed on master, not committed\n")
        master = _git(["rev-parse", "master"], cwd=local).stdout

        applied = _apply(local, env)

        assert applied.returncode == 0, applied.stderr
        assert _git(["rev-parse", "master"], cwd=local).stdout == master
        assert _git(["branch", "--show-current"], cwd=local).stdout.strip() == "master"
        assert (local / "readme.txt").read_text() == "changed on master, not committed\n"
        assert _rewritten_subjects(local, feature) == _REWRITTEN

    @pytest.mark.parametrize("switched", [False, True])
    def test_the_summary_says_that_only_the_branch_moved(self, git_repo, switched):
        local, feature, env = git_repo
        _run_until_apply(local, env, feature, "lightweight")
        if switched:
            _git(["checkout", "master"], cwd=local)
        assert _apply(local, env).returncode == 0

        summary = _run(["bash", _script("summarize.sh")], cwd=local, input_text="{}", env=env)

        assert "Working tree  : untouched; only the branch moved" in summary.stdout

    def test_a_commit_made_just_before_the_ref_move_is_not_dropped(self, git_repo, tmp_path):
        local, feature, env = git_repo
        _run_until_apply(local, env, feature, "lightweight")
        _git(["checkout", "master"], cwd=local)
        late = _git(
            ["commit-tree", f"{feature}^{{tree}}", "-p", feature, "-m", "late work"], cwd=local
        ).stdout.strip()
        # A `git` that moves the source branch when apply lists the worktrees,
        # which is after its first look at the branch tip.
        real_git = shutil.which("git")
        shim = tmp_path / "shim" / "git"
        shim.parent.mkdir()
        shim.write_text(
            "#!/bin/sh\n"
            'if [ "$1 $2" = "worktree list" ]; then\n'
            f'    "{real_git}" update-ref "refs/heads/{feature}" {late}\n'
            "fi\n"
            f'exec "{real_git}" "$@"\n'
        )
        shim.chmod(0o755)

        applied = _apply(local, {**env, "PATH": f"{shim.parent}{os.pathsep}{env['PATH']}"})

        assert applied.returncode != 0
        assert f"'{feature}' moved while optimize ran" in applied.stderr
        assert _git(["rev-parse", feature], cwd=local).stdout.strip() == late

    def test_a_bisect_is_reported_although_a_cherry_pick_stopped_on_top_of_it(self, git_repo):
        local, feature, env = git_repo
        _start_operation(local, feature, "bisect")
        assert _git(["cherry-pick", "other"], cwd=local, check=False).returncode != 0

        result = _check(local, env, feature)

        assert result.returncode != 0
        assert f"a bisect is in progress on '{feature}'" in result.stderr

    def test_a_patch_series_in_progress_stops_the_run(self, git_repo, tmp_path):
        local, feature, env = git_repo
        _start_operation(local, feature, "merge")
        _git(["merge", "--abort"], cwd=local)
        patches = tmp_path / "patches"
        _git(["format-patch", "-1", "other", "-o", str(patches)], cwd=local)
        patch = next(patches.iterdir())
        assert _git(["am", str(patch)], cwd=local, check=False).returncode != 0

        result = _check(local, env, feature)

        assert result.returncode != 0
        assert f"a patch series (git am) is in progress on '{feature}'" in result.stderr

    def test_an_unfinished_series_of_cherry_picks_stops_the_run(self, git_repo):
        local, feature, env = git_repo
        _start_operation(local, feature, "merge")
        _git(["merge", "--abort"], cwd=local)
        _git(["checkout", "other"], cwd=local)
        (local / "notes.txt").write_text("second\n")
        _git(["add", "notes.txt"], cwd=local)
        _git(["commit", "-m", "second commit to pick"], cwd=local)
        _git(["checkout", feature], cwd=local)
        assert _git(["cherry-pick", "other~1", "other"], cwd=local, check=False).returncode != 0
        # Committing the resolution by hand leaves only the sequencer behind.
        (local / "ui.py").write_text("def login_form(): return 'resolved'\n")
        _git(["commit", "-am", "resolved"], cwd=local)

        result = _check(local, env, feature)

        assert result.returncode != 0
        assert f"a cherry-pick or revert is in progress on '{feature}'" in result.stderr

    def test_the_apply_refuses_a_commit_with_other_files(self, git_repo):
        local, feature, env = git_repo
        _run_until_apply(local, env, feature, "lightweight")
        other_files = _git(
            ["commit-tree", "master^{tree}", "-p", "master", "-m", "other files"], cwd=local
        ).stdout.strip()
        with _state_path(local).open("a") as state:
            state.write(f"REBUILT_HEAD={other_files}\n")
        tip = _git(["rev-parse", feature], cwd=local).stdout

        applied = _apply(local, env)

        assert applied.returncode != 0
        assert "does not hold the same files" in applied.stderr
        assert _git(["rev-parse", feature], cwd=local).stdout == tip


def _make_own_branch_with_the_scratch_name(local: Path, feature: str) -> str:
    """Create `<feature>-optimize` as a branch of the user's, with a commit of its own.

    Returns the commit it points at. The caller stays on *feature*.
    """
    _git(["checkout", "-b", f"{feature}-optimize", "master"], cwd=local)
    (local / "mine.py").write_text("def mine(): pass\n")
    _git(["add", "mine.py"], cwd=local)
    _git(["commit", "-m", "feat: work of my own"], cwd=local)
    _git(["checkout", feature], cwd=local)
    return _git(["rev-parse", f"{feature}-optimize"], cwd=local).stdout.strip()


class TestOptimizeLeavesOtherBranchesAlone:
    """optimize deletes only the scratch branch it made, and rewrites only a local branch."""

    def test_a_branch_of_the_user_with_the_scratch_name_stops_the_run(self, git_repo):
        local, feature, env = git_repo
        own_commit = _make_own_branch_with_the_scratch_name(local, feature)

        result = _check(local, env, feature)

        assert result.returncode != 0
        assert (
            f"PRECONDITION FAILED: a branch named '{feature}-optimize' exists and is not checked "
            "out in optimize's scratch worktree, so it is left as it is." in result.stderr
        )
        assert f"git branch -m {feature}-optimize <new-name>" in result.stderr
        assert f"delete it with 'git branch -D {feature}-optimize'" in result.stderr
        assert _git(["rev-parse", f"{feature}-optimize"], cwd=local).stdout.strip() == own_commit
        assert not (local / ".git" / "optimize-worktrees").exists()

    def test_create_side_branch_keeps_a_branch_that_appeared_after_the_first_step(self, git_repo):
        local, feature, env = git_repo
        assert _check(local, env, feature).returncode == 0
        own_commit = _make_own_branch_with_the_scratch_name(local, feature)

        result = _run(
            ["bash", _script("create-side-branch.sh")],
            cwd=local,
            input_text="",
            env=env,
            check=False,
        )

        assert result.returncode != 0
        assert f"ERROR: a branch named '{feature}-optimize' exists" in result.stderr
        assert _git(["rev-parse", f"{feature}-optimize"], cwd=local).stdout.strip() == own_commit

    def test_cleanup_keeps_a_branch_that_is_not_in_the_scratch_worktree(self, git_repo):
        local, feature, env = git_repo
        assert _check(local, env, feature).returncode == 0
        own_commit = _make_own_branch_with_the_scratch_name(local, feature)

        result = _run(
            ["bash", _script("cleanup-side-branch.sh")],
            cwd=local,
            input_text="{}",
            env=env,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert (
            f"branch '{feature}-optimize' is not checked out in optimize's scratch worktree"
            in result.stderr
        )
        assert _git(["rev-parse", f"{feature}-optimize"], cwd=local).stdout.strip() == own_commit

    def test_the_lightweight_strategy_does_not_need_the_scratch_name(self, git_repo):
        local, feature, env = git_repo
        own_commit = _make_own_branch_with_the_scratch_name(local, feature)

        _run_full_rewrite(local, env, source_branch=feature, strategy="lightweight")

        assert _rewritten_subjects(local, feature) == _REWRITTEN
        assert _git(["rev-parse", f"{feature}-optimize"], cwd=local).stdout.strip() == own_commit

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_a_source_branch_that_is_only_on_origin_stops_the_run_in_the_first_step(
        self, git_repo, strategy
    ):
        local, feature, env = git_repo
        _git(["checkout", "master"], cwd=local)
        _git(["branch", "-D", feature], cwd=local)
        _state_path(local).unlink(missing_ok=True)

        result = _run(
            ["bash", _script("check-preconditions.sh")],
            cwd=local,
            input_text=json.dumps(
                {"source_branch": feature, "mode": "default", "strategy": strategy}
            ),
            env=env,
            check=False,
        )

        assert result.returncode != 0
        assert (
            f"PRECONDITION FAILED: source branch '{feature}' exists on origin but not locally"
            in result.stderr
        )
        assert f"git branch {feature} origin/{feature}" in result.stderr
        assert not _state_path(local).exists()
        assert not (local / ".git" / "optimize-worktrees").exists()
        assert _git(["branch", "--list", f"{feature}*"], cwd=local).stdout.strip() == ""


def _subjects_of_the_branch(local: Path, feature: str) -> list[str]:
    """Return the subjects of the commits that the branch has and the target branch has not."""
    return _git(
        ["log", "--format=%s", f"refs/heads/master..refs/heads/{feature}"], cwd=local
    ).stdout.splitlines()


class TestOptimizeUsesTheBranchWhenATagHasItsName:
    """Git reads a short name as a tag before it reads it as a branch."""

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    @pytest.mark.parametrize("caller_on", ["source", "master"])
    def test_a_tag_named_like_the_source_branch_does_not_stop_the_run(
        self, git_repo, strategy, caller_on
    ):
        local, feature, env = git_repo
        _git(["tag", feature, "master"], cwd=local)
        if caller_on == "master":
            _git(["checkout", "master"], cwd=local)
        tag_commit = _git(["rev-parse", f"refs/tags/{feature}"], cwd=local).stdout

        summary = _run_full_rewrite(local, env, source_branch=feature, strategy=strategy)

        assert _subjects_of_the_branch(local, feature) == _REWRITTEN
        assert _git(["rev-parse", f"refs/tags/{feature}"], cwd=local).stdout == tag_commit
        tip = _git(["rev-parse", "--short", f"refs/heads/{feature}"], cwd=local).stdout.strip()
        assert f"Source now at : {tip}" in summary.stdout
        assert "History       : 4 commits -> 2 commits" in summary.stdout

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_a_tag_on_the_source_branch_with_its_name_does_not_shorten_the_rewrite(
        self, git_repo, strategy
    ):
        local, feature, env = git_repo
        _git(["tag", feature, f"refs/heads/{feature}~1"], cwd=local)
        tree = _git(["rev-parse", f"refs/heads/{feature}^{{tree}}"], cwd=local).stdout

        _run_full_rewrite(local, env, source_branch=feature, strategy=strategy)

        assert _subjects_of_the_branch(local, feature) == _REWRITTEN
        assert _git(["rev-parse", f"refs/heads/{feature}^{{tree}}"], cwd=local).stdout == tree

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_a_tag_named_like_the_target_does_not_rewrite_commits_of_the_target(
        self, git_repo_no_origin, strategy
    ):
        local, feature, env = git_repo_no_origin
        _git(["checkout", "master"], cwd=local)
        (local / "notes.txt").write_text("on the target\n")
        _git(["add", "notes.txt"], cwd=local)
        _git(["commit", "-m", "docs: notes on the target"], cwd=local)
        _git(["checkout", feature], cwd=local)
        _git(["rebase", "master"], cwd=local)
        _git(["tag", "master", "refs/heads/master~1"], cwd=local)
        target_tip = _git(["rev-parse", "refs/heads/master"], cwd=local).stdout.strip()

        summary = _run_full_rewrite(local, env, source_branch=feature, strategy=strategy)

        assert _subjects_of_the_branch(local, feature) == _REWRITTEN
        merge_base = _git(
            ["merge-base", "refs/heads/master", f"refs/heads/{feature}"], cwd=local
        ).stdout.strip()
        assert merge_base == target_tip
        assert "History       : 4 commits -> 2 commits" in summary.stdout

    @pytest.mark.parametrize("strategy", ["worktree-isolated", "lightweight"])
    def test_the_name_git_gives_such_a_branch_is_understood(self, git_repo_no_origin, strategy):
        local, feature, env = git_repo_no_origin
        _git(["tag", feature, "master"], cwd=local)
        _git(["tag", "master", "master"], cwd=local)

        summary = _run_full_rewrite(
            local,
            env,
            source_branch=f"heads/{feature}",
            target_branch="heads/master",
            strategy=strategy,
        )

        assert _subjects_of_the_branch(local, feature) == _REWRITTEN
        assert f"Source branch : {feature}\n" in summary.stdout

    def test_the_printed_push_command_works_when_a_tag_has_the_name_of_the_branch(self, git_repo):
        local, feature, env = git_repo
        _git(["tag", feature, "master"], cwd=local)
        summary = _run_full_rewrite(local, env, source_branch=feature).stdout
        printed = [line.split(": ", 1)[1] for line in summary.splitlines() if "Next step" in line]
        assert printed == [f"git push --force-with-lease origin refs/heads/{feature}"]

        _run(printed[0].split(), cwd=local)

        refs = (f"refs/heads/{feature}", f"refs/remotes/origin/{feature}")
        rewritten, pushed = _git(["rev-parse", *refs], cwd=local).stdout.split()
        assert pushed == rewritten

    def test_without_a_tag_the_run_names_the_branches_as_before(self, git_repo):
        local, feature, env = git_repo

        summary = _run_full_rewrite(local, env, source_branch=feature)

        assert "Target        : master  (ref origin/master)" in summary.stdout
        assert f"New history (origin/master..{feature}):" in summary.stdout
