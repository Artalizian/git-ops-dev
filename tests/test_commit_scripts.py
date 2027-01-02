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
"""Focused per-script tests for the commit node scripts.

Each test invokes the deterministic script nodes directly with crafted inputs
on an isolated throwaway git repository, covering the behavior that a
happy-path engine run alone would not exercise:

- check-preconditions: rebase/mainline-guard/staging-strategy detection and the
  clean no-op when there is nothing to commit; the optional trigger-time
  target-branch switch and its interaction with the mainline guard and an
  in-progress rebase.
- stage: applies the staging strategy and emits the agent context.
- execute-plan: produces atomic commits from a plan and retries once past a
  pre-commit hook that re-formats files.
- validate-commits: enforces the conventional-commit format and fails on a
  violation.
- push: skips on a detached HEAD and when no remote is configured.
- summarize / noop-end: emit a structured human-readable result.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).parent.parent / "nodes" / "commit" / "scripts"


def _run(cmd, cwd, input_text=None, env=None, check=True):
    result = subprocess.run(
        cmd,
        cwd=str(cwd),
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


def _script(name: str) -> str:
    return str(_SCRIPTS_DIR / name)


@pytest.fixture()
def repo(tmp_path):
    """A fresh git repository with one initial commit on branch 'work'."""
    local = tmp_path / "repo"
    local.mkdir()
    _git(["init", "-b", "work"], cwd=local)
    _git(["config", "user.email", "test@example.com"], cwd=local)
    _git(["config", "user.name", "Test"], cwd=local)
    (local / "seed.txt").write_text("seed\n")
    _git(["add", "seed.txt"], cwd=local)
    _git(["commit", "-m", "chore: seed"], cwd=local)
    return local


def _state_path(repo: Path) -> Path:
    return repo / ".git" / "commit.state"


def _last_stdout_line(result) -> str:
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return lines[-1] if lines else ""


# --- check-preconditions --------------------------------------------------


def test_check_preconditions_no_changes_is_noop(repo):
    """A clean tree routes to the `no-changes` no-op channel."""
    result = _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    assert _last_stdout_line(result) == "no-changes"


def test_check_preconditions_stage_all_when_nothing_staged(repo):
    """An unstaged modification selects the stage-all strategy and has-changes."""
    (repo / "new.txt").write_text("hello\n")
    result = _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    assert _last_stdout_line(result) == "has-changes"
    state = _state_path(repo).read_text()
    assert "STAGING_STRATEGY=stage-all" in state


def test_check_preconditions_pre_staged_strategy(repo):
    """Pre-staged files select the pre-staged strategy."""
    (repo / "a.txt").write_text("a\n")
    (repo / "b.txt").write_text("b\n")
    _git(["add", "a.txt"], cwd=repo)
    result = _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    assert _last_stdout_line(result) == "has-changes"
    state = _state_path(repo).read_text()
    assert "STAGING_STRATEGY=pre-staged" in state


def test_check_preconditions_message_wording_threaded(repo):
    """The optional trigger-time wording is persisted for the agent node.

    The wording is stored %q-quoted (spaces escaped) so the state file stays a
    re-sourceable KEY=value document; assert it round-trips back to the original
    value when the state file is sourced by a downstream node."""
    (repo / "new.txt").write_text("hello\n")
    wording = "configure custom password for secrets"
    payload = json.dumps({"message": wording})
    _run([_script("check-preconditions.sh")], cwd=repo, input_text=payload)
    sourced = _run(
        ["bash", "-c", f'source "{_state_path(repo)}"; printf "%s" "$USER_MESSAGE"'],
        cwd=repo,
    ).stdout
    assert sourced == wording


def test_mainline_guard_detach_fallback(repo):
    """On the protected mainline the detach fallback detaches HEAD, off mainline."""
    _git(["branch", "-m", "work", "master"], cwd=repo)
    artalized = repo / ".artalized"
    artalized.mkdir()
    (artalized / "config.json").write_text(json.dumps({"mainline_branch": "master"}))
    (repo / "new.txt").write_text("hello\n")
    result = _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    assert _last_stdout_line(result) == "has-changes"
    # HEAD is now detached: no current branch name.
    branch = _git(["branch", "--show-current"], cwd=repo).stdout.strip()
    assert branch == ""
    assert "GUARD_ACTION=detach" in _state_path(repo).read_text()


def test_mainline_guard_create_branch_fallback(repo):
    """The create-branch fallback moves off mainline onto a fresh work branch."""
    _git(["branch", "-m", "work", "master"], cwd=repo)
    artalized = repo / ".artalized"
    artalized.mkdir()
    (artalized / "config.json").write_text(
        json.dumps(
            {"mainline_branch": "master", "mainline_commit_guard_fallback": "create-branch"}
        )
    )
    (repo / "new.txt").write_text("hello\n")
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    branch = _git(["branch", "--show-current"], cwd=repo).stdout.strip()
    assert branch != "" and branch != "master"
    assert "GUARD_ACTION=create-branch" in _state_path(repo).read_text()


@pytest.mark.parametrize("name", ["main", "master"])
def test_the_main_branch_is_guarded_without_any_configuration(repo, name):
    _git(["branch", "-m", "work", name], cwd=repo)
    (repo / "new.txt").write_text("hello\n")
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == ""
    assert "GUARD_ACTION=detach" in _state_path(repo).read_text()


@pytest.mark.parametrize("name", ["main", "master"])
def test_the_first_commits_of_a_repository_land_on_its_main_branch(tmp_path, name):
    origin = tmp_path / "origin.git"
    _git(["init", "--bare", "-b", name, str(origin)], cwd=tmp_path)
    repo = tmp_path / "new"
    repo.mkdir()
    _git(["init", "-b", name], cwd=repo)
    _git(["config", "user.email", "test@example.com"], cwd=repo)
    _git(["config", "user.name", "Test"], cwd=repo)
    _git(["remote", "add", "origin", str(origin)], cwd=repo)
    (repo / "a.txt").write_text("a\n")
    (repo / "b.txt").write_text("b\n")
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    _run([_script("stage.sh")], cwd=repo, input_text="has-changes")
    plan = [
        {"message": "feat(a): add a", "files": ["a.txt"]},
        {"message": "feat(b): add b", "files": ["b.txt"]},
    ]
    result = _run([_script("execute-plan.sh")], cwd=repo, input_text=json.dumps(plan))
    _run([_script("validate-commits.sh")], cwd=repo, input_text=result.stdout)
    _run([_script("push.sh")], cwd=repo, input_text="{}")
    _run([_script("summarize.sh")], cwd=repo, input_text="{}")
    assert _git(["log", "--format=%s", name], cwd=origin).stdout.split("\n")[:2] == [
        "feat(b): add b",
        "feat(a): add a",
    ]
    assert _git(["status", "--porcelain"], cwd=repo).stdout == ""


def test_the_only_branch_of_a_repository_is_not_taken_for_the_main_one(repo):
    (repo / "new.txt").write_text("hello\n")
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "work"


def test_a_repository_can_allow_commits_on_its_main_branch(repo):
    _git(["branch", "-m", "work", "main"], cwd=repo)
    (repo / ".artalized").mkdir()
    (repo / ".artalized" / "config.json").write_text(
        json.dumps({"mainline_commit_guard_fallback": "allow"})
    )
    (repo / "new.txt").write_text("hello\n")
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "main"


def test_check_preconditions_switches_to_target_branch(repo):
    """An explicit target_branch input switches the checkout before
    staging, so a UI-triggered run can commit onto a branch other than
    whatever happens to be checked out."""
    _git(["branch", "feature"], cwd=repo)
    (repo / "new.txt").write_text("hello\n")
    payload = json.dumps({"target_branch": "feature"})
    result = _run([_script("check-preconditions.sh")], cwd=repo, input_text=payload)
    assert _last_stdout_line(result) == "has-changes"
    branch = _git(["branch", "--show-current"], cwd=repo).stdout.strip()
    assert branch == "feature"
    assert "CURRENT_BRANCH=feature" in _state_path(repo).read_text()


def test_check_preconditions_target_branch_missing_fails(repo):
    """A target_branch that does not exist locally or on origin fails the
    precondition step with a clear error rather than a raw git error."""
    (repo / "new.txt").write_text("hello\n")
    payload = json.dumps({"target_branch": "does-not-exist"})
    result = _run(
        [_script("check-preconditions.sh")], cwd=repo, input_text=payload, check=False
    )
    assert result.returncode != 0
    assert "does-not-exist" in result.stderr


def test_check_preconditions_target_branch_still_mainline_guarded(repo):
    """Requesting the protected mainline branch as target_branch does not
    bypass the mainline guard — the run is still routed off mainline."""
    _git(["branch", "-m", "work", "master"], cwd=repo)
    _git(["checkout", "-b", "other"], cwd=repo)
    artalized = repo / ".artalized"
    artalized.mkdir()
    (artalized / "config.json").write_text(json.dumps({"mainline_branch": "master"}))
    (repo / "new.txt").write_text("hello\n")
    payload = json.dumps({"target_branch": "master"})
    result = _run([_script("check-preconditions.sh")], cwd=repo, input_text=payload)
    assert _last_stdout_line(result) == "has-changes"
    branch = _git(["branch", "--show-current"], cwd=repo).stdout.strip()
    assert branch == ""
    assert "GUARD_ACTION=detach" in _state_path(repo).read_text()


def test_check_preconditions_target_branch_during_rebase_fails(repo):
    """Switching branches mid-rebase is refused with a clear error instead of
    a confusing raw git failure."""
    git_dir = repo / ".git" / "rebase-merge"
    git_dir.mkdir()
    _git(["branch", "feature"], cwd=repo)
    payload = json.dumps({"target_branch": "feature"})
    result = _run(
        [_script("check-preconditions.sh")], cwd=repo, input_text=payload, check=False
    )
    assert result.returncode != 0
    assert "rebase is in progress" in result.stderr


# --- stage ----------------------------------------------------------------


def test_stage_emits_agent_context(repo):
    """stage applies the strategy and emits files + diff JSON for the agent."""
    (repo / "x.py").write_text("print('x')\n")
    (repo / "y.py").write_text("print('y')\n")
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    result = _run([_script("stage.sh")], cwd=repo, input_text="has-changes")
    payload = json.loads(_last_stdout_line(result))
    assert set(payload["files"]) == {"x.py", "y.py"}
    assert "diff" in payload and payload["diff"]
    # stage unstages again so execute-plan owns per-group staging.
    staged = _git(["diff", "--cached", "--name-only"], cwd=repo).stdout.strip()
    assert staged == ""


# --- execute-plan ---------------------------------------------------------


def _prime_for_plan(repo: Path, files: dict[str, str]):
    for name, content in files.items():
        (repo / name).write_text(content)
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    _run([_script("stage.sh")], cwd=repo, input_text="has-changes")


def test_execute_plan_creates_atomic_commits(repo):
    """execute-plan produces exactly one commit per group, each atomic."""
    _prime_for_plan(repo, {"auth.py": "a\n", "db.py": "d\n"})
    plan = json.dumps(
        {
            "groups": [
                {"message": "feat(auth): add auth module", "files": ["auth.py"]},
                {"message": "feat(db): add db module", "files": ["db.py"]},
            ]
        }
    )
    result = _run([_script("execute-plan.sh")], cwd=repo, input_text=plan)
    assert json.loads(_last_stdout_line(result))["commits_created"] == 2
    subjects = _git(["log", "-2", "--pretty=%s"], cwd=repo).stdout.split("\n")
    assert "feat(db): add db module" in subjects
    assert "feat(auth): add auth module" in subjects
    # Working tree is clean afterwards.
    assert _git(["status", "--porcelain"], cwd=repo).stdout.strip() == ""


def _commit_all(repo: Path, check: bool = True):
    """Run the scripts up to the commit, with one group that holds every listed file."""
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    staged = json.loads(
        _last_stdout_line(_run([_script("stage.sh")], cwd=repo, input_text="has-changes"))
    )
    plan = json.dumps([{"message": "feat(x): change x", "files": staged["files"]}])
    return _run([_script("execute-plan.sh")], cwd=repo, input_text=plan, check=check)


def _stage_first_line_only(repo: Path) -> None:
    (repo / "seed.txt").write_text("seed\nstaged\n")
    _git(["add", "seed.txt"], cwd=repo)
    (repo / "seed.txt").write_text("seed\nstaged\nleft out\n")


def test_only_the_staged_part_of_a_file_is_committed(repo):
    _stage_first_line_only(repo)
    _commit_all(repo)
    assert _git(["show", "HEAD:seed.txt"], cwd=repo).stdout == "seed\nstaged\n"
    assert (repo / "seed.txt").read_text() == "seed\nstaged\nleft out\n"


def test_a_retry_after_a_hook_leaves_the_unstaged_part_out(repo):
    _install_hook(
        repo,
        "pre-commit",
        'marker="$(git rev-parse --git-dir)/hook-ran"\n'
        'if [ ! -f "$marker" ]; then touch "$marker"; exit 1; fi\n',
    )
    _stage_first_line_only(repo)
    _commit_all(repo)
    assert _git(["show", "HEAD:seed.txt"], cwd=repo).stdout == "seed\nstaged\n"


def test_a_refused_commit_keeps_what_was_staged(repo):
    _install_hook(repo, "pre-commit", "exit 1\n")
    _stage_first_line_only(repo)
    assert _commit_all(repo, check=False).returncode != 0
    assert _git(["show", ":seed.txt"], cwd=repo).stdout == "seed\nstaged\n"


def test_a_file_outside_the_selection_is_refused(repo):
    (repo / "in.txt").write_text("in\n")
    (repo / "out.txt").write_text("out\n")
    _git(["add", "in.txt"], cwd=repo)
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    _run([_script("stage.sh")], cwd=repo, input_text="has-changes")
    plan = json.dumps([{"message": "feat(x): add x", "files": ["in.txt", "out.txt"]}])
    result = _run([_script("execute-plan.sh")], cwd=repo, input_text=plan, check=False)
    assert result.returncode != 0
    assert "'out.txt'" in result.stderr
    assert _git(["diff", "--cached", "--name-only"], cwd=repo).stdout == "in.txt\n"


@pytest.mark.parametrize("staged", [True, False])
def test_a_renamed_file_leaves_no_copy_behind(repo, staged):
    if staged:
        _git(["mv", "seed.txt", "renamed.txt"], cwd=repo)
    else:
        (repo / "seed.txt").rename(repo / "renamed.txt")
    _commit_all(repo)
    assert _git(["ls-files"], cwd=repo).stdout == "renamed.txt\n"
    assert _git(["status", "--porcelain"], cwd=repo).stdout == ""


def test_names_with_unusual_characters_are_committed(repo):
    for name in ("caf\u00e9.txt", "[id].tsx", "two words.txt"):
        (repo / name).write_text("x\n")
    _commit_all(repo)
    assert _git(["status", "--porcelain"], cwd=repo).stdout == ""


def test_execute_plan_retries_past_precommit_hook(repo):
    """A pre-commit hook that reformats the file is retried once and succeeds."""
    hook_dir = repo / ".git" / "hooks"
    hook = hook_dir / "pre-commit"
    # First invocation reformats the staged file and fails; the marker makes the
    # second invocation a no-op that passes.
    hook.write_text(
        "#!/usr/bin/env bash\n"
        'marker="$(git rev-parse --git-dir)/hook-ran"\n'
        'if [ ! -f "$marker" ]; then\n'
        '  touch "$marker"\n'
        '  echo "formatted" >> fmt.py\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n"
    )
    hook.chmod(0o755)
    _prime_for_plan(repo, {"fmt.py": "x\n"})
    plan = json.dumps({"groups": [{"message": "feat(fmt): add fmt", "files": ["fmt.py"]}]})
    result = _run([_script("execute-plan.sh")], cwd=repo, input_text=plan)
    assert json.loads(_last_stdout_line(result))["commits_created"] == 1
    # The formatter's change made it into the commit.
    committed = _git(["show", "HEAD:fmt.py"], cwd=repo).stdout
    assert "formatted" in committed


def _install_hook(repo: Path, name: str, body: str) -> None:
    hook = repo / ".git" / "hooks" / name
    hook.write_text("#!/usr/bin/env bash\n" + body)
    hook.chmod(0o755)


def _run_single_group_plan(repo: Path, files: dict[str, str]):
    _prime_for_plan(repo, files)
    plan = json.dumps({"groups": [{"message": "feat(x): add x", "files": list(files)}]})
    return _run([_script("execute-plan.sh")], cwd=repo, input_text=plan, check=False)


def test_execute_plan_names_plain_pre_commit_hook_and_exit_code(repo):
    """A plain pre-commit hook that refuses is named with its exit code."""
    _install_hook(repo, "pre-commit", "exit 3\n")
    result = _run_single_group_plan(repo, {"x.py": "x\n"})
    assert result.returncode != 0
    assert (
        "ERROR: commit for group 0 ('feat(x): add x') refused by hook 'pre-commit' (exit code 3)."
        in result.stderr
    )


def test_execute_plan_names_commit_msg_hook_when_pre_commit_passes(repo):
    """With a passing pre-commit, the refusing commit-msg hook is named."""
    _install_hook(repo, "pre-commit", "exit 0\n")
    _install_hook(repo, "commit-msg", "exit 5\n")
    result = _run_single_group_plan(repo, {"x.py": "x\n"})
    assert result.returncode != 0
    assert "refused by hook 'commit-msg' (exit code 5)" in result.stderr


def test_execute_plan_names_pre_commit_framework_hook(repo):
    """pre-commit framework output names the failing hook id and exit code."""
    _install_hook(
        repo,
        "pre-commit",
        "echo 'ruff.....Failed'\necho '- hook id: ruff'\necho '- exit code: 1'\nexit 1\n",
    )
    result = _run_single_group_plan(repo, {"x.py": "x\n"})
    assert result.returncode != 0
    assert "refused by hook 'ruff' (exit code 1)" in result.stderr


def test_execute_plan_reports_generic_failure_without_a_hook(repo):
    """A commit failing with no hook installed never invents a hook name."""
    _run(["git", "config", "user.useConfigOnly", "true"], cwd=repo)
    _run(["git", "config", "--unset", "user.email"], cwd=repo)
    env = os.environ.copy()
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    _prime_for_plan(repo, {"x.py": "x\n"})
    plan = json.dumps({"groups": [{"message": "feat(x): add x", "files": ["x.py"]}]})
    result = _run([_script("execute-plan.sh")], cwd=repo, input_text=plan, env=env, check=False)
    assert result.returncode != 0
    assert "refused by hook" not in result.stderr
    assert "'git commit' failed for group 0" in result.stderr


def test_execute_plan_retry_success_emits_no_diagnostic(repo):
    """A hook that passes on the retry leaves no refusal diagnostic."""
    _install_hook(
        repo,
        "pre-commit",
        'marker="$(git rev-parse --git-dir)/hook-ran"\n'
        'if [ ! -f "$marker" ]; then touch "$marker"; exit 1; fi\n'
        "exit 0\n",
    )
    result = _run_single_group_plan(repo, {"x.py": "x\n"})
    assert result.returncode == 0
    assert "refused by hook" not in result.stderr


# --- validate-commits -----------------------------------------------------


def test_validate_commits_accepts_conventional(repo):
    _prime_for_plan(repo, {"ok.py": "o\n"})
    plan = json.dumps({"groups": [{"message": "feat(ok): add ok", "files": ["ok.py"]}]})
    _run([_script("execute-plan.sh")], cwd=repo, input_text=plan)
    result = _run([_script("validate-commits.sh")], cwd=repo, input_text="{}")
    assert result.returncode == 0


def test_validate_commits_rejects_non_conventional(repo):
    """A non-conforming message recorded by execute-plan fails validation."""
    # Prime state + a commit, then poison the recorded commit list in the state
    # file so validate-commits sees a non-conforming subject. execute-plan
    # records the list base64-encoded on the CREATED_COMMITS_B64 line, so the
    # poisoned list is re-encoded the same way.
    import base64
    import re

    _prime_for_plan(repo, {"bad.py": "b\n"})
    plan = json.dumps({"groups": [{"message": "feat(bad): add bad", "files": ["bad.py"]}]})
    _run([_script("execute-plan.sh")], cwd=repo, input_text=plan)
    state_path = _state_path(repo)
    sha = _git(["rev-parse", "--short", "HEAD"], cwd=repo).stdout.strip()
    poisoned_list = f"{sha}\tthis is not conventional\n"
    poisoned_b64 = base64.b64encode(poisoned_list.encode()).decode()
    content = state_path.read_text()
    content = re.sub(
        r"^CREATED_COMMITS_B64=.*$",
        f"CREATED_COMMITS_B64={poisoned_b64}",
        content,
        flags=re.MULTILINE,
    )
    state_path.write_text(content)
    result = _run([_script("validate-commits.sh")], cwd=repo, input_text="{}", check=False)
    assert result.returncode != 0
    assert "Conventional Commits" in result.stderr


# --- push -----------------------------------------------------------------


def _validate(repo, env=None):
    """Run validate-commits.sh and return its outputs."""
    output_file = repo.parent / "outputs.json"
    _run(
        [_script("validate-commits.sh")],
        cwd=repo,
        input_text="{}",
        env={**os.environ, **(env or {}), "ARTALIZED_OUTPUT_FILE": str(output_file)},
    )
    return json.loads(output_file.read_text())


def _commit_one_file(repo):
    _prime_for_plan(repo, {"p.py": "p\n"})
    plan = json.dumps({"groups": [{"message": "feat(p): add p", "files": ["p.py"]}]})
    _run([_script("execute-plan.sh")], cwd=repo, input_text=plan)


def test_nothing_is_pushed_without_a_remote(repo):
    _commit_one_file(repo)
    assert _validate(repo) == {"can_push": False, "branch": "work"}
    assert "PUSH_DISPOSITION=skipped-no-remote" in _state_path(repo).read_text()


def test_nothing_is_pushed_from_a_detached_head(repo):
    _commit_one_file(repo)
    _git(["checkout", "--detach"], cwd=repo)
    assert _validate(repo) == {"can_push": False, "branch": ""}
    assert "PUSH_DISPOSITION=skipped-detached-head" in _state_path(repo).read_text()


def test_a_branch_that_changed_during_the_run_is_not_pushed(repo):
    _commit_one_file(repo)
    _git(["checkout", "-B", "main"], cwd=repo)
    result = _run([_script("validate-commits.sh")], cwd=repo, input_text="{}", check=False)
    assert result.returncode != 0
    assert "is now on 'main'" in result.stderr


@pytest.mark.parametrize("sandboxed", [True, False])
def test_an_https_origin_is_pushed_only_outside_the_sandbox(repo, sandboxed):
    """In the sandbox the engine rewrites the origin to its own helper."""
    url = "https://example.invalid/shop.git"
    _git(["remote", "add", "origin", url], cwd=repo)
    _commit_one_file(repo)
    rewrite = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "url.artalized::origin.insteadOf",
        "GIT_CONFIG_VALUE_0": url,
    }
    assert _validate(repo, rewrite if sandboxed else {}) == {
        "can_push": not sandboxed,
        "branch": "work",
    }


def test_a_run_can_start_on_no_branch(repo):
    """The command line names a detached checkout `HEAD`, which is not a branch."""
    _git(["checkout", "--detach"], cwd=repo)
    (repo / "new.txt").write_text("hello\n")
    _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": "HEAD"}),
    )
    assert "CURRENT_BRANCH=''" in _state_path(repo).read_text()


# --- summarize / noop-end -------------------------------------------------


def test_summarize_emits_structured_result(repo):
    _prime_for_plan(repo, {"s.py": "s\n"})
    plan = json.dumps({"groups": [{"message": "feat(s): add s", "files": ["s.py"]}]})
    _run([_script("execute-plan.sh")], cwd=repo, input_text=plan)
    _validate(repo)
    result = _run([_script("summarize.sh")], cwd=repo, input_text="{}")
    assert "commit: commits created" in result.stdout
    assert "feat(s): add s" in result.stdout
    # The terminal node consumes the state file.
    assert not _state_path(repo).exists()


def test_summarize_says_how_to_keep_commits_made_off_the_main_branch(repo):
    _git(["branch", "-m", "work", "main"], cwd=repo)
    (repo / "new.txt").write_text("hello\n")
    _commit_all(repo)
    _validate(repo)
    result = _run([_script("summarize.sh")], cwd=repo, input_text="{}")
    assert "You were on main" in result.stdout
    assert "git switch -c" in result.stdout


def test_noop_end_emits_clean_result(repo):
    _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}")
    result = _run([_script("noop-end.sh")], cwd=repo, input_text="{}")
    assert "no changes to commit" in result.stdout.lower()
    assert not _state_path(repo).exists()


def test_a_branch_name_is_never_run_as_a_command(repo):
    """The state file is sourced by later nodes, so a branch name must stay text."""
    _git(["checkout", "-b", "topic/$(touch${IFS}owned)"], cwd=repo)
    _prime_for_plan(repo, {"a.py": "a\n"})
    plan = json.dumps({"groups": [{"message": "feat(a): add a", "files": ["a.py"]}]})
    _run([_script("execute-plan.sh")], cwd=repo, input_text=plan)
    _validate(repo)
    _run([_script("summarize.sh")], cwd=repo, input_text="{}")
    assert not (repo / "owned").exists()


# --- the switch to a target branch ------------------------------------------

_MINE = "my own settings\n"
_IN_THE_WAY = (
    "holds files that git does not track there, and the run would overwrite or delete them, "
    "because the run writes a file in the same place: {named}. Move them out of that directory, "
    "then run again. Nothing was changed"
)


_NO_SUCH_BRANCH = (
    "ERROR: could not switch to target branch '{name}'. It has to be a branch that exists locally "
    "or on a remote: the remote that checkout.defaultRemote names, then origin, otherwise the only "
    "remote that has it. Nothing was changed."
)


def _target_with(repo: Path, name: str) -> None:
    """Make a branch `target` that has a file *name*, and leave the checkout on `work`."""
    _git(["checkout", "-b", "target"], cwd=repo)
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text("tracked\n")
    _git(["add", "--force", name], cwd=repo)
    _git(["commit", "-m", f"chore: track {name}"], cwd=repo)
    _git(["checkout", "work"], cwd=repo)


def _ignore(repo: Path, pattern: str) -> None:
    exclude = _git(["rev-parse", "--git-path", "info/exclude"], cwd=repo).stdout.strip()
    with (repo / exclude).open("a", encoding="utf-8") as handle:
        handle.write(f"{pattern}\n")


def _switch_to_target(repo: Path, target: str = "target"):
    """Run the first step with a change to commit and *target* as the branch to commit on."""
    (repo / "seed.txt").write_text("seed\nchanged\n")
    return _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": target}),
        check=False,
    )


def _assert_stopped_over(result, repo: Path, named: str) -> None:
    assert result.returncode == 1, result.stdout
    assert _IN_THE_WAY.format(named=named) in " ".join(result.stderr.split())
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "work"
    assert (repo / "seed.txt").read_text() == "seed\nchanged\n"


@pytest.mark.parametrize(
    ("tracked", "pattern", "mine", "named"),
    [
        ("local.cfg", "local.cfg", "local.cfg", "local.cfg"),
        ("cache/index.txt", "cache", "cache", "cache"),
        ("cache", "cache/", "cache/mine.bin", "cache/mine.bin"),
        ("build/out.txt", "build/", "build/out.txt", "build/out.txt"),
    ],
    ids=["file", "file-where-a-folder-has-to-be", "folder-where-a-file-has-to-be", "ignored-folder"],
)
def test_an_ignored_file_in_the_place_of_a_file_of_the_target_stops_the_switch(
    repo, tracked, pattern, mine, named
):
    _target_with(repo, tracked)
    _ignore(repo, pattern)
    (repo / mine).parent.mkdir(parents=True, exist_ok=True)
    (repo / mine).write_text(_MINE)

    result = _switch_to_target(repo)

    _assert_stopped_over(result, repo, named)
    assert (repo / mine).read_text() == _MINE


def test_an_untracked_file_in_the_place_of_a_file_of_the_target_is_named(repo):
    _target_with(repo, "local.cfg")
    (repo / "local.cfg").write_text(_MINE)

    result = _switch_to_target(repo)

    _assert_stopped_over(result, repo, "local.cfg")
    assert "exists locally or on a remote" not in result.stderr


def test_an_ignored_repository_in_the_place_of_a_file_of_the_target_stops_the_switch(repo):
    _target_with(repo, "vendor")
    _ignore(repo, "vendor/")
    _git(["init", "--quiet", "vendor"], cwd=repo)
    (repo / "vendor" / "own.txt").write_text(_MINE)

    result = _switch_to_target(repo)

    _assert_stopped_over(result, repo, "vendor/")
    assert (repo / "vendor" / "own.txt").read_text() == _MINE


@pytest.mark.parametrize("taken", ["libs/sub", "libs"])
@pytest.mark.parametrize("inner", [False, True], ids=["submodule", "submodule-in-a-submodule"])
def test_an_own_file_in_a_submodule_that_a_file_of_the_target_replaces_stops_the_switch(
    repo, tmp_path, taken, inner
):
    _target_with(repo, taken)
    allow = ["-c", "protocol.file.allow=always"]
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
    sources = [tmp_path / "source", tmp_path / "inner-source"]
    for source in sources:
        _git(["init", "--quiet", str(source)], cwd=tmp_path)
        (source / "inside.txt").write_text("tracked\n")
        _git(["add", "inside.txt"], cwd=source)
        _git([*identity, "commit", "--quiet", "-m", "chore: inside"], cwd=source)
    if inner:
        _git([*allow, "submodule", "--quiet", "add", str(sources[1]), "inner"], cwd=sources[0])
        _git([*identity, "commit", "--quiet", "-m", "chore: inner"], cwd=sources[0])
    _git([*allow, "submodule", "--quiet", "add", str(sources[0]), "libs/sub"], cwd=repo)
    _git(["commit", "--quiet", "-m", "chore: add a submodule"], cwd=repo)
    _git([*allow, "submodule", "--quiet", "update", "--init", "--recursive"], cwd=repo)
    own = "libs/sub/inner/own.txt" if inner else "libs/sub/own.txt"
    (repo / own).write_text(_MINE)

    result = _switch_to_target(repo)

    _assert_stopped_over(result, repo, own)
    assert (repo / own).read_text() == _MINE


def test_an_ignored_file_in_a_linked_worktree_stops_the_switch_there(repo, tmp_path):
    _target_with(repo, "local.cfg")
    _git(["checkout", "-b", "parking"], cwd=repo)
    linked = tmp_path / "linked"
    _git(["worktree", "add", "--quiet", str(linked), "work"], cwd=repo)
    _ignore(linked, "local.cfg")
    (linked / "local.cfg").write_text(_MINE)

    result = _switch_to_target(linked)

    _assert_stopped_over(result, linked, "local.cfg")
    assert (linked / "local.cfg").read_text() == _MINE


def test_files_that_the_target_has_no_file_in_the_place_of_do_not_stop_the_switch(repo):
    _target_with(repo, "src/app.py")
    _ignore(repo, "*.log")
    (repo / "debug.log").write_text(_MINE)
    (repo / "src").mkdir()
    (repo / "src" / "trace.log").write_text(_MINE)
    (repo / "new.txt").write_text("to commit\n")

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    assert _last_stdout_line(result) == "has-changes"
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"
    assert (repo / "debug.log").read_text() == _MINE
    assert (repo / "src" / "trace.log").read_text() == _MINE
    assert (repo / "new.txt").read_text() == "to commit\n"


@pytest.mark.parametrize("given", ["target", "heads/target"])
def test_a_tag_named_like_the_target_branch_does_not_take_the_checkout_off_it(repo, given):
    _git(["branch", "target"], cwd=repo)
    _git(["tag", "target"], cwd=repo)

    result = _switch_to_target(repo, given)

    assert result.returncode == 0, result.stderr
    assert _git(["symbolic-ref", "HEAD"], cwd=repo).stdout.strip() == "refs/heads/target"
    assert "CURRENT_BRANCH=target" in _state_path(repo).read_text()


def test_the_name_git_gives_the_branch_you_are_on_does_not_switch(repo):
    """With a tag `work`, git's short name of the branch `work` is `heads/work`."""
    _git(["tag", "work"], cwd=repo)

    result = _switch_to_target(repo, "heads/work")

    assert result.returncode == 0, result.stderr
    assert _git(["symbolic-ref", "HEAD"], cwd=repo).stdout.strip() == "refs/heads/work"
    assert "CURRENT_BRANCH=work" in _state_path(repo).read_text()
    assert "HEAD_DETACHED=0" in _state_path(repo).read_text()


def test_a_tag_is_not_a_branch_to_commit_on(repo):
    _git(["tag", "v1"], cwd=repo)

    result = _switch_to_target(repo, "v1")

    assert result.returncode == 1, result.stdout
    assert _NO_SUCH_BRANCH.format(name="v1") in result.stderr
    assert _git(["symbolic-ref", "HEAD"], cwd=repo).stdout.strip() == "refs/heads/work"


def test_the_branch_is_pushed_although_a_tag_has_its_name(repo, tmp_path):
    remote = tmp_path / "remote.git"
    _git(["init", "--quiet", "--bare", str(remote)], cwd=tmp_path)
    _git(["remote", "add", "origin", str(remote)], cwd=repo)
    _git(["tag", "work"], cwd=repo)
    _commit_one_file(repo)
    assert _validate(repo) == {"can_push": True, "branch": "work"}

    result = _run([_script("push.sh")], cwd=repo, input_text="{}", check=False)

    assert result.returncode == 0, result.stderr
    pushed = _git(["rev-parse", "refs/heads/work"], cwd=remote).stdout
    assert pushed == _git(["rev-parse", "refs/heads/work"], cwd=repo).stdout
    assert _git(["tag", "--list"], cwd=remote).stdout == ""


def _target_only_on(repo: Path, tmp_path: Path, *remotes: str) -> str:
    """Push a branch `target` that has `local.cfg` to *remotes*, delete it here, return its commit."""
    _target_with(repo, "local.cfg")
    commit = _git(["rev-parse", "refs/heads/target"], cwd=repo).stdout.strip()
    for remote in remotes:
        bare = tmp_path / f"{remote}.git"
        _git(["init", "--quiet", "--bare", str(bare)], cwd=tmp_path)
        _git(["remote", "add", remote, str(bare)], cwd=repo)
        _git(["push", "--quiet", remote, "target"], cwd=repo)
    _git(["branch", "--quiet", "-D", "target"], cwd=repo)
    return commit


def _assert_on_target_tracking(repo: Path, remote: str, commit: str) -> None:
    assert _git(["symbolic-ref", "HEAD"], cwd=repo).stdout.strip() == "refs/heads/target"
    assert _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip() == commit
    assert _git(["config", "branch.target.remote"], cwd=repo).stdout.strip() == remote
    assert _git(["config", "branch.target.merge"], cwd=repo).stdout.strip() == "refs/heads/target"


@pytest.mark.parametrize("remotes", [("origin",), ("upstream",), ("origin", "upstream")], ids="+".join)
def test_a_branch_that_is_only_on_a_remote_is_created_from_it(repo, tmp_path, remotes):
    commit = _target_only_on(repo, tmp_path, *remotes)

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    _assert_on_target_tracking(repo, remotes[0], commit)


@pytest.mark.parametrize("remote", ["origin", "upstream"])
def test_an_ignored_file_stops_the_switch_to_a_branch_that_is_only_on_a_remote(
    repo, tmp_path, remote
):
    _target_only_on(repo, tmp_path, remote)
    _ignore(repo, "local.cfg")
    (repo / "local.cfg").write_text(_MINE)

    result = _switch_to_target(repo)

    _assert_stopped_over(result, repo, "local.cfg")
    assert (repo / "local.cfg").read_text() == _MINE


def test_a_tag_named_like_a_branch_of_origin_does_not_stop_the_switch(repo, tmp_path):
    commit = _target_only_on(repo, tmp_path, "origin")
    _git(["tag", "target"], cwd=repo)

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    _assert_on_target_tracking(repo, "origin", commit)


def test_a_branch_that_two_remotes_other_than_origin_have_is_not_chosen_between(repo, tmp_path):
    _target_only_on(repo, tmp_path, "first", "second")

    result = _switch_to_target(repo)

    assert result.returncode == 1, result.stdout
    assert _NO_SUCH_BRANCH.format(name="target") in result.stderr
    assert _git(["symbolic-ref", "HEAD"], cwd=repo).stdout.strip() == "refs/heads/work"


@pytest.mark.parametrize("given", ["-", "--detach"])
def test_a_name_that_starts_with_a_dash_is_not_a_branch_to_switch_to(repo, given):
    _target_with(repo, "local.cfg")
    _git(["checkout", "--quiet", "target"], cwd=repo)
    _git(["checkout", "--quiet", "work"], cwd=repo)
    _ignore(repo, "local.cfg")
    (repo / "local.cfg").write_text(_MINE)

    result = _switch_to_target(repo, given)

    assert result.returncode == 1, result.stdout
    assert f"ERROR: '{given}' is not a branch name. Nothing was changed." in result.stderr
    assert _git(["symbolic-ref", "HEAD"], cwd=repo).stdout.strip() == "refs/heads/work"
    assert (repo / "local.cfg").read_text() == _MINE


def test_a_switch_during_a_merge_is_stopped_and_leaves_the_merge(repo):
    _target_with(repo, "src/app.py")
    _git(["branch", "side", "target"], cwd=repo)
    _git(["merge", "--quiet", "--no-ff", "--no-commit", "side"], cwd=repo)

    result = _switch_to_target(repo)

    assert result.returncode == 1, result.stdout
    assert (
        "ERROR: could not switch to target branch 'target'; git's message above says why. "
        "Nothing was changed."
    ) in result.stderr
    assert _git(["rev-parse", "--verify", "MERGE_HEAD"], cwd=repo).returncode == 0
    assert _git(["symbolic-ref", "HEAD"], cwd=repo).stdout.strip() == "refs/heads/work"


def _stop_tracking_secret(repo: Path, on_target: str) -> None:
    """Track `.secret` on `work` and `target`, then stop tracking it on `work` and keep the file."""
    (repo / ".secret").write_text("tracked\n")
    _git(["add", ".secret"], cwd=repo)
    _git(["commit", "-m", "chore: track .secret"], cwd=repo)
    _git(["checkout", "-b", "target"], cwd=repo)
    (repo / ".secret").write_text(on_target)
    _git(["commit", "--allow-empty", "--all", "-m", "chore: target"], cwd=repo)
    _git(["checkout", "work"], cwd=repo)
    _git(["rm", "--quiet", "--cached", ".secret"], cwd=repo)
    _ignore(repo, ".secret")
    (repo / ".secret").write_text(_MINE)


def test_a_file_you_stopped_tracking_that_the_switch_does_not_write_is_taken_along(repo):
    _stop_tracking_secret(repo, on_target="tracked\n")

    result = _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": "target"}),
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert _last_stdout_line(result) == "has-changes"
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"
    assert (repo / ".secret").read_text() == _MINE
    assert _git(["status", "--porcelain"], cwd=repo).stdout == "D  .secret\n"


def test_a_file_you_stopped_tracking_that_differs_on_the_target_stops_the_switch(repo):
    _stop_tracking_secret(repo, on_target="of the target\n")

    result = _switch_to_target(repo)

    _assert_stopped_over(result, repo, ".secret")
    assert (repo / ".secret").read_text() == _MINE


def test_a_branch_without_a_commit_yet_looks_at_every_file_of_the_target(repo):
    _target_with(repo, "local.cfg")
    _git(["checkout", "--quiet", "--orphan", "fresh"], cwd=repo)
    _git(["rm", "--quiet", "-r", "--cached", "."], cwd=repo)
    _ignore(repo, "local.cfg")
    (repo / "local.cfg").write_text(_MINE)

    result = _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": "target"}),
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert _IN_THE_WAY.format(named="local.cfg, seed.txt") in " ".join(result.stderr.split())
    assert (repo / "local.cfg").read_text() == _MINE


def _switch_and_assert_nothing_changed(repo: Path, target: str) -> str:
    """Run a first step that has to fail on *target*, assert nothing changed, return its stderr."""
    (repo / "seed.txt").write_text("seed\nchanged\n")
    (repo / "staged.txt").write_text("staged\n")
    _git(["add", "staged.txt"], cwd=repo)
    before = _git(["status", "--porcelain=v2"], cwd=repo).stdout

    result = _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": target}),
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert _git(["status", "--porcelain=v2"], cwd=repo).stdout == before
    assert _git(["symbolic-ref", "HEAD"], cwd=repo).stdout.strip() == "refs/heads/work"
    assert _git(["branch", "--list", target], cwd=repo).stdout == ""
    return result.stderr


def _refused_by_git(target: str) -> str:
    return (
        f"ERROR: could not switch to target branch '{target}'; git's message above says why. "
        "Nothing was changed."
    )


def test_a_remote_branch_that_cannot_be_tracked_leaves_the_checkout_as_it_was(repo, tmp_path):
    _target_only_on(repo, tmp_path, "origin")
    # As in a clone of one branch, after a fetch of another branch by its name.
    _git(["config", "remote.origin.fetch", "+refs/heads/work:refs/remotes/origin/work"], cwd=repo)

    stderr = _switch_and_assert_nothing_changed(repo, "target")

    assert _refused_by_git("target") in stderr


def test_a_branch_that_cannot_be_created_leaves_the_checkout_as_it_was(repo, tmp_path):
    _target_only_on(repo, tmp_path, "origin")
    _git(["update-ref", "refs/remotes/origin/feature", "refs/remotes/origin/target"], cwd=repo)
    _git(["branch", "feature/x"], cwd=repo)

    stderr = _switch_and_assert_nothing_changed(repo, "feature")

    assert _refused_by_git("feature") in stderr


def test_a_branch_of_a_remote_that_git_refuses_to_switch_to_is_not_left_behind(repo, tmp_path):
    _target_with(repo, "seed.txt")
    _git(["remote", "add", "origin", str(tmp_path / "origin.git")], cwd=repo)
    _git(["update-ref", "refs/remotes/origin/target", "refs/heads/target"], cwd=repo)
    _git(["branch", "--quiet", "-D", "target"], cwd=repo)

    stderr = _switch_and_assert_nothing_changed(repo, "target")

    assert _refused_by_git("target") in stderr


@pytest.mark.parametrize("other", ["origin", "one"])
def test_the_default_remote_of_the_checkout_comes_first(repo, tmp_path, other):
    _target_only_on(repo, tmp_path, other, "up")
    ours = _git(["commit-tree", "-p", "work", "-m", "chore: up", "work^{tree}"], cwd=repo)
    _git(["update-ref", "refs/remotes/up/target", ours.stdout.strip()], cwd=repo)
    _git(["config", "checkout.defaultRemote", "up"], cwd=repo)

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    _assert_on_target_tracking(repo, "up", ours.stdout.strip())


# --- a switch that git reports as failed after it is done ------------------------

_FAILING_HOOK = "echo 'hook: tool missing' >&2\nexit 3\n"
_SWITCH_DONE = (
    "ERROR: the checkout is now on {now_on}, but git reported a failure after the switch; its "
    "message is above. A post-checkout hook that fails does that. Your uncommitted changes are "
    "still there and nothing was committed. Run commit again to commit {commits}{way_back}.\n"
)


def _assert_stopped_after_the_switch(result, repo: Path, message: str, branch: str) -> None:
    assert result.returncode == 1, result.stdout
    assert result.stdout == ""
    assert result.stderr.endswith(message), result.stderr
    assert "Nothing was changed" not in result.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == branch
    assert (repo / "seed.txt").read_text() == "seed\nchanged\n"
    assert not _state_path(repo).exists()


@pytest.mark.parametrize("start", ["work", "no branch"])
def test_a_hook_that_fails_after_the_switch_does_not_make_the_run_say_nothing_changed(repo, start):
    _target_with(repo, "local.cfg")
    way_back = "'git switch work'"
    if start == "no branch":
        _git(["checkout", "--detach"], cwd=repo)
        commit = _git(["rev-parse", "--short", "HEAD"], cwd=repo).stdout.strip()
        way_back = f"'git switch --detach {commit}'"
    _install_hook(repo, "post-checkout", _FAILING_HOOK)

    result = _switch_to_target(repo)

    message = _SWITCH_DONE.format(
        now_on="'target'", commits="on 'target'", way_back=f", or go back with {way_back}"
    )
    _assert_stopped_after_the_switch(result, repo, message, "target")
    again = _switch_to_target(repo)
    assert _last_stdout_line(again) == "has-changes"


def test_a_branch_that_the_run_created_is_named_when_a_hook_fails_after_the_switch(repo, tmp_path):
    _target_only_on(repo, tmp_path, "origin")
    _install_hook(repo, "post-checkout", _FAILING_HOOK)

    result = _switch_to_target(repo)

    message = _SWITCH_DONE.format(
        now_on="'target', which the run created from 'origin/target'",
        commits="on 'target'",
        way_back=", or go back with 'git switch work' and 'git branch -d target'",
    )
    _assert_stopped_after_the_switch(result, repo, message, "target")
    assert "cannot delete branch" not in result.stderr


def test_no_way_back_is_named_to_a_branch_that_had_no_commit(repo):
    _target_with(repo, "local.cfg")
    _git(["checkout", "--orphan", "empty"], cwd=repo)
    _git(["rm", "--quiet", "-r", "--force", "."], cwd=repo)
    (repo / "new.txt").write_text("to commit\n")
    _install_hook(repo, "post-checkout", _FAILING_HOOK)

    result = _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": "target"}),
        check=False,
    )

    assert result.returncode == 1, result.stdout
    message = _SWITCH_DONE.format(now_on="'target'", commits="on 'target'", way_back="")
    assert result.stderr.endswith(message), result.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"
    assert (repo / "new.txt").read_text() == "to commit\n"


@pytest.mark.parametrize("fallback", ["detach", "create-branch"])
def test_a_hook_that_fails_when_the_run_leaves_the_main_branch_is_reported(repo, fallback):
    _git(["branch", "-m", "work", "main"], cwd=repo)
    (repo / ".artalized").mkdir()
    (repo / ".artalized" / "config.json").write_text(
        json.dumps({"mainline_commit_guard_fallback": fallback})
    )
    _install_hook(repo, "post-checkout", _FAILING_HOOK)
    (repo / "seed.txt").write_text("seed\nchanged\n")

    result = _run([_script("check-preconditions.sh")], cwd=repo, input_text="{}", check=False)

    branch = _git(["branch", "--show-current"], cwd=repo).stdout.strip()
    if fallback == "detach":
        message = _SWITCH_DONE.format(
            now_on="no branch, which keeps the commit off 'main'",
            commits="there",
            way_back=", or go back with 'git switch main'",
        )
    else:
        assert branch.startswith("work/commit-")
        message = _SWITCH_DONE.format(
            now_on=f"the new branch '{branch}', which the run created to keep the commit off 'main'",
            commits=f"on '{branch}'",
            way_back=f", or go back with 'git switch main' and 'git branch -d {branch}'",
        )
    _assert_stopped_after_the_switch(result, repo, message, branch)


def test_a_switch_that_git_refuses_still_says_that_nothing_changed(repo, tmp_path):
    _target_with(repo, "seed.txt")
    _git(["remote", "add", "origin", str(tmp_path / "origin.git")], cwd=repo)
    _git(["update-ref", "refs/remotes/origin/target", "refs/heads/target"], cwd=repo)
    _git(["branch", "--quiet", "-D", "target"], cwd=repo)
    _install_hook(repo, "post-checkout", _FAILING_HOOK)

    stderr = _switch_and_assert_nothing_changed(repo, "target")

    assert _refused_by_git("target") in stderr


# --- submodules that git moves along with the switch ------------------------------

_ALLOW = ["-c", "protocol.file.allow=always"]
_IDENTITY = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
_SUBMODULE_WORK = (
    "has `submodule.recurse` set, so the switch would also move its submodules, and git would "
    "discard this there without asking: {named}. Commit that work, or move the files out of the "
    "submodule, then run again. Nothing was changed"
)


def _commit_in(directory: Path, name: str, content: str) -> str:
    """Commit the file *name* in the repository at *directory* and return the commit."""
    (directory / name).write_text(content)
    _git(["add", "--force", name], cwd=directory)
    _git([*_IDENTITY, "commit", "--quiet", "-m", f"chore: {name}"], cwd=directory)
    return _git(["rev-parse", "HEAD"], cwd=directory).stdout.strip()


def _move_submodule(directory: Path, path: str, commit: str) -> None:
    """Commit, in the repository at *directory*, that its submodule *path* is at *commit*."""
    _git(["fetch", "--quiet"], cwd=directory / path)
    _git(["checkout", "--quiet", commit], cwd=directory / path)
    _git(["add", path], cwd=directory)
    _git([*_IDENTITY, "commit", "--quiet", "-m", f"chore: move {path}"], cwd=directory)


def _submodule_that_the_target_moves(repo: Path, tmp_path: Path) -> Path:
    """Add a submodule `lib`, and a branch `target` on which it is at a commit with `build.log`.

    The checkout stays on `work`, with the submodule at the commit that `work` records.
    """
    source = tmp_path / "source"
    _git(["init", "--quiet", str(source)], cwd=tmp_path)
    first = _commit_in(source, "inside.txt", "tracked\n")
    second = _commit_in(source, "build.log", "tracked\n")
    _git([*_ALLOW, "submodule", "--quiet", "add", str(source), "lib"], cwd=repo)
    _move_submodule(repo, "lib", first)
    _git(["checkout", "--quiet", "-b", "target"], cwd=repo)
    _move_submodule(repo, "lib", second)
    _git(["checkout", "--quiet", "work"], cwd=repo)
    _git(["checkout", "--quiet", first], cwd=repo / "lib")
    assert _git(["status", "--porcelain"], cwd=repo).stdout == ""
    return repo / "lib"


def _work_in(lib: Path, kind: str) -> str:
    """Put work of the given kind into the submodule and return how the refusal names it."""
    if kind == "own commit":
        _commit_in(lib, "own.txt", _MINE)
        return "lib (is at another commit than the branch you are on records)"
    if kind == "changed file":
        (lib / "inside.txt").write_text(_MINE)
        return "lib (has uncommitted changes)"
    if kind == "ignored file":
        _ignore(lib, "build.log")
    (lib / "build.log").write_text(_MINE)
    return "lib/build.log"


def _everything_in(lib: Path) -> str:
    """The commit of the submodule, its status with ignored files, and its diff."""
    return "".join(
        _git(arguments, cwd=lib).stdout
        for arguments in (["rev-parse", "HEAD"], ["status", "--porcelain", "--ignored"], ["diff"])
    )


@pytest.mark.parametrize("kind", ["ignored file", "untracked file", "changed file", "own commit"])
def test_work_in_a_submodule_that_git_would_move_along_stops_the_switch(repo, tmp_path, kind):
    lib = _submodule_that_the_target_moves(repo, tmp_path)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    named = _work_in(lib, kind)
    before = _everything_in(lib)

    result = _switch_to_target(repo)

    assert result.returncode == 1, result.stdout
    expected = _SUBMODULE_WORK.format(named=named)
    if kind == "own commit":
        expected = expected.replace(
            "Commit that work, or move the files out of the submodule",
            "Record it in the branch you are on",
        )
    assert f"{repo} {expected}" in " ".join(result.stderr.split())
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "work"
    assert _everything_in(lib) == before
    assert (repo / "seed.txt").read_text() == "seed\nchanged\n"


def test_work_in_a_submodule_inside_a_submodule_stops_the_switch(repo, tmp_path):
    inner_source, source = tmp_path / "inner-source", tmp_path / "source"
    for directory in (inner_source, source):
        _git(["init", "--quiet", str(directory)], cwd=tmp_path)
    inner_first = _commit_in(inner_source, "inside.txt", "tracked\n")
    inner_second = _commit_in(inner_source, "build.log", "tracked\n")
    _git([*_ALLOW, "submodule", "--quiet", "add", str(inner_source), "inner"], cwd=source)
    _move_submodule(source, "inner", inner_first)
    first = _git(["rev-parse", "HEAD"], cwd=source).stdout.strip()
    _move_submodule(source, "inner", inner_second)
    second = _git(["rev-parse", "HEAD"], cwd=source).stdout.strip()
    _git([*_ALLOW, "submodule", "--quiet", "add", str(source), "lib"], cwd=repo)
    _move_submodule(repo, "lib", first)
    _git(["checkout", "--quiet", "-b", "target"], cwd=repo)
    _move_submodule(repo, "lib", second)
    _git(["checkout", "--quiet", "work"], cwd=repo)
    _git(["checkout", "--quiet", first], cwd=repo / "lib")
    _git([*_ALLOW, "submodule", "--quiet", "update", "--init", "--recursive"], cwd=repo)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    inner = repo / "lib" / "inner"
    _ignore(inner, "build.log")
    (inner / "build.log").write_text(_MINE)

    result = _switch_to_target(repo)

    assert result.returncode == 1, result.stdout
    named = _SUBMODULE_WORK.format(named="lib/inner/build.log")
    assert f"{repo} {named}" in " ".join(result.stderr.split())
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "work"
    assert (inner / "build.log").read_text() == _MINE


def test_a_submodule_without_work_in_the_way_follows_the_switch(repo, tmp_path):
    lib = _submodule_that_the_target_moves(repo, tmp_path)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    _ignore(lib, "*.tmp")
    (lib / "notes.txt").write_text(_MINE)
    (lib / "scratch.tmp").write_text(_MINE)

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"
    assert (lib / "build.log").read_text() == "tracked\n"
    assert (lib / "notes.txt").read_text() == _MINE
    assert (lib / "scratch.tmp").read_text() == _MINE


@pytest.mark.parametrize("kind", ["ignored file", "changed file", "own commit"])
def test_without_the_setting_a_switch_leaves_the_submodule_and_its_work(repo, tmp_path, kind):
    lib = _submodule_that_the_target_moves(repo, tmp_path)
    _work_in(lib, kind)
    before = _everything_in(lib)

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"
    assert _everything_in(lib) == before


@pytest.mark.parametrize("kind", ["ignored file", "changed file", "own commit"])
def test_work_in_a_submodule_that_both_branches_have_alike_is_taken_along(repo, tmp_path, kind):
    lib = _submodule_that_the_target_moves(repo, tmp_path)
    _git(["branch", "alike", "work"], cwd=repo)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    _work_in(lib, kind)
    before = _everything_in(lib)

    result = _switch_to_target(repo, "alike")

    assert result.returncode == 0, result.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "alike"
    assert _everything_in(lib) == before


# --- the push command that the summary prints -------------------------------------


def test_the_printed_push_command_works_when_a_tag_has_the_name_of_the_branch(repo, tmp_path):
    remote = tmp_path / "remote.git"
    _git(["init", "--quiet", "--bare", str(remote)], cwd=tmp_path)
    url = "https://example.invalid/shop.git"
    _git(["remote", "add", "origin", url], cwd=repo)
    _git(["tag", "work"], cwd=repo)
    _commit_one_file(repo)
    # As in the sandbox, where the engine rewrites the origin to its own helper.
    sandbox = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "url.artalized::origin.insteadOf",
        "GIT_CONFIG_VALUE_0": url,
    }
    assert _validate(repo, sandbox) == {"can_push": False, "branch": "work"}
    summary = _run([_script("summarize.sh")], cwd=repo, input_text="{}").stdout
    printed = [line.split(": ", 1)[1] for line in summary.splitlines() if "Push them with" in line]
    assert printed == ["git push -u origin refs/heads/work"]
    _git(["remote", "set-url", "origin", str(remote)], cwd=repo)

    _run(printed[0].split(), cwd=repo)

    pushed = _git(["rev-parse", "refs/heads/work"], cwd=remote).stdout
    assert pushed == _git(["rev-parse", "refs/heads/work"], cwd=repo).stdout
    assert _git(["tag", "--list"], cwd=remote).stdout == ""
    assert _git(["config", "branch.work.merge"], cwd=repo).stdout.strip() == "refs/heads/work"


# --- submodules inside a submodule that moves -------------------------------------


def _submodule_with_one_inside(repo: Path, tmp_path: Path) -> Path:
    """Add a submodule `lib` that moves on `target`, with `lib/inner` alike on both branches.

    Returns the folder of the inner one.
    """
    inner_source, source = tmp_path / "inner-source", tmp_path / "source"
    for directory in (inner_source, source):
        _git(["init", "--quiet", str(directory)], cwd=tmp_path)
    _commit_in(inner_source, "inside.txt", "tracked\n")
    _git([*_ALLOW, "submodule", "--quiet", "add", str(inner_source), "inner"], cwd=source)
    _git([*_IDENTITY, "commit", "--quiet", "-m", "chore: inner"], cwd=source)
    first = _git(["rev-parse", "HEAD"], cwd=source).stdout.strip()
    second = _commit_in(source, "more.txt", "tracked\n")
    _git([*_ALLOW, "submodule", "--quiet", "add", str(source), "lib"], cwd=repo)
    _move_submodule(repo, "lib", first)
    _git(["checkout", "--quiet", "-b", "target"], cwd=repo)
    _move_submodule(repo, "lib", second)
    _git(["checkout", "--quiet", "work"], cwd=repo)
    _git(["checkout", "--quiet", first], cwd=repo / "lib")
    _git([*_ALLOW, "submodule", "--quiet", "update", "--init", "--recursive"], cwd=repo)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    assert _git(["status", "--porcelain"], cwd=repo).stdout == ""
    return repo / "lib" / "inner"


@pytest.mark.parametrize("kind", ["changed file", "staged file", "own commit"])
def test_work_inside_a_moved_submodule_stops_the_switch_also_where_the_commit_stays(
    repo, tmp_path, kind
):
    inner = _submodule_with_one_inside(repo, tmp_path)
    named = "lib/inner (has uncommitted changes)"
    if kind == "own commit":
        _commit_in(inner, "own.txt", _MINE)
        named = "lib/inner (is at another commit than the branch you are on records)"
    else:
        (inner / "inside.txt").write_text(_MINE)
    if kind == "staged file":
        _git(["add", "inside.txt"], cwd=inner)
    before = _everything_in(inner)

    result = _switch_to_target(repo)

    assert result.returncode == 1, result.stdout
    assert f"without asking: {named}. " in " ".join(result.stderr.split())
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "work"
    assert _everything_in(inner) == before


# --- a submodule that only the branch of the run records --------------------------


def _submodule_only_on_the_target(repo: Path, tmp_path: Path) -> Path:
    """Add a submodule `lib` on the branch `target` only, and leave it populated on `work`."""
    source = tmp_path / "source"
    _git(["init", "--quiet", str(source)], cwd=tmp_path)
    _commit_in(source, "inside.txt", "tracked\n")
    _commit_in(source, "build.log", "tracked\n")
    _git(["checkout", "--quiet", "-b", "target"], cwd=repo)
    _git([*_ALLOW, "submodule", "--quiet", "add", str(source), "lib"], cwd=repo)
    _git([*_IDENTITY, "commit", "--quiet", "-m", "chore: add lib"], cwd=repo)
    # Without the setting git leaves the folder of the submodule as it is.
    _git(["checkout", "--quiet", "work"], cwd=repo)
    return repo / "lib"


def _assert_refused_for_submodule_work(result, repo: Path, named: str) -> None:
    assert result.returncode == 1, result.stdout
    assert f"without asking: {named}. " in " ".join(result.stderr.split())


@pytest.mark.parametrize("kind", ["changed file", "untracked file", "ignored file", "own commit"])
def test_work_in_a_populated_submodule_that_only_the_target_records_stops_the_switch(
    repo, tmp_path, kind
):
    lib = _submodule_only_on_the_target(repo, tmp_path)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    commit = _git(["rev-parse", "target:lib"], cwd=repo).stdout.strip()
    elsewhere = (
        f"lib (is at another commit than {commit[:12]}, which the branch you switch to records)"
    )
    named = f"lib (has uncommitted changes; the branch you switch to records {commit[:12]})"
    if kind == "own commit":
        _commit_in(lib, "own.txt", _MINE)
        named = elsewhere
    elif kind == "changed file":
        (lib / "inside.txt").write_text(_MINE)
    else:
        # The commit before has no `build.log`, so git does not track the file there.
        _git(["checkout", "--quiet", "HEAD~1"], cwd=lib)
        if kind == "ignored file":
            _ignore(lib, "build.log")
        (lib / "build.log").write_text(_MINE)
        named = f"{elsewhere}, lib/build.log"
    before = _everything_in(lib)

    result = _switch_to_target(repo)

    _assert_refused_for_submodule_work(result, repo, named)
    assert (
        "In that submodule, keep your work on a branch, move the named files out, and check out "
        "the commit named above, then run again."
    ) in " ".join(result.stderr.split())
    assert _everything_in(lib) == before

    _follow_the_advice(lib, tmp_path, kind, commit)
    again = _switch_to_target(repo)

    assert again.returncode == 0, again.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"


def _follow_the_advice(lib: Path, tmp_path: Path, kind: str, commit: str) -> None:
    """Do in the submodule what the refusal says."""
    if kind in ("changed file", "own commit"):
        _git(["checkout", "--quiet", "-b", "keep"], cwd=lib)
    if kind == "changed file":
        _git([*_IDENTITY, "commit", "--quiet", "--all", "-m", "chore: keep"], cwd=lib)
    if kind in ("untracked file", "ignored file"):
        (lib / "build.log").rename(tmp_path / "build.log")
    _git(["checkout", "--quiet", commit], cwd=lib)


def _leftover_folder(repo: Path, tmp_path: Path, name: str) -> Path:
    """Leave a folder `lib` without a repository on `work`, with the file *name* in it."""
    lib = _submodule_only_on_the_target(repo, tmp_path)
    shutil.rmtree(lib)
    lib.mkdir()
    (lib / name).write_text(_MINE)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    return lib


@pytest.mark.parametrize("repository", ["kept", "gone"])
def test_a_file_in_the_folder_of_a_submodule_that_the_target_adds_stops_the_switch(
    repo, tmp_path, repository
):
    lib = _leftover_folder(repo, tmp_path, "build.log")
    if repository == "gone":
        shutil.rmtree(repo / ".git" / "modules")

    result = _switch_to_target(repo)

    _assert_refused_for_submodule_work(result, repo, "lib/build.log")
    assert (lib / "build.log").read_text() == _MINE


def test_another_file_in_the_folder_of_a_submodule_that_the_target_adds_is_taken_along(
    repo, tmp_path
):
    lib = _leftover_folder(repo, tmp_path, "notes.txt")

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    assert (lib / "notes.txt").read_text() == _MINE


def test_work_in_a_submodule_stops_the_switch_from_a_branch_without_a_commit(repo, tmp_path):
    lib = _submodule_only_on_the_target(repo, tmp_path)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    _git(["checkout", "--quiet", "--orphan", "empty"], cwd=repo)
    _git(["rm", "--quiet", "-r", "--cached", "."], cwd=repo)
    (repo / "seed.txt").unlink()
    (lib / "inside.txt").write_text(_MINE)

    result = _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": "target"}),
        check=False,
    )

    commit = _git(["rev-parse", "target:lib"], cwd=repo).stdout.strip()[:12]
    named = f"lib (has uncommitted changes; the branch you switch to records {commit})"
    _assert_refused_for_submodule_work(result, repo, named)
    assert (lib / "inside.txt").read_text() == _MINE


def test_work_in_a_submodule_that_only_the_new_commit_of_a_submodule_records_stops_the_switch(
    repo, tmp_path
):
    inner_source, source = tmp_path / "inner-source", tmp_path / "source"
    for directory in (inner_source, source):
        _git(["init", "--quiet", str(directory)], cwd=tmp_path)
    _commit_in(inner_source, "inside.txt", "tracked\n")
    first = _commit_in(source, "inside.txt", "tracked\n")
    _git([*_ALLOW, "submodule", "--quiet", "add", str(inner_source), "inner"], cwd=source)
    _git([*_IDENTITY, "commit", "--quiet", "-m", "chore: inner"], cwd=source)
    second = _git(["rev-parse", "HEAD"], cwd=source).stdout.strip()
    _git([*_ALLOW, "submodule", "--quiet", "add", str(source), "lib"], cwd=repo)
    _move_submodule(repo, "lib", first)
    _git(["checkout", "--quiet", "-b", "target"], cwd=repo)
    _move_submodule(repo, "lib", second)
    _git([*_ALLOW, "submodule", "--quiet", "update", "--init", "--recursive"], cwd=repo)
    # Without the setting git leaves the folder of the inner one as it is.
    _git(["checkout", "--quiet", "work"], cwd=repo)
    _git(["checkout", "--quiet", first], cwd=repo / "lib")
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    inner = repo / "lib" / "inner"
    (inner / "inside.txt").write_text(_MINE)

    result = _switch_to_target(repo)

    commit = _git(["rev-parse", "HEAD"], cwd=inner).stdout.strip()[:12]
    named = f"lib/inner (has uncommitted changes; the branch you switch to records {commit})"
    _assert_refused_for_submodule_work(result, repo, named)
    assert (inner / "inside.txt").read_text() == _MINE


# --- submodules that git leaves alone ---------------------------------------------


@pytest.mark.parametrize(
    "setting", [("submodule.lib.active", "false"), ("submodule.active", "elsewhere")]
)
def test_work_in_a_submodule_that_is_not_active_is_taken_along(repo, tmp_path, setting):
    lib = _submodule_that_the_target_moves(repo, tmp_path)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    if setting[0] == "submodule.active":
        _git(["config", "--unset", "submodule.lib.active"], cwd=repo, check=False)
    _git(["config", *setting], cwd=repo)
    (lib / "inside.txt").write_text(_MINE)
    before = _everything_in(lib)

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"
    assert _everything_in(lib) == before


def test_work_in_a_repository_without_an_entry_in_gitmodules_is_taken_along(repo):
    lib = repo / "lib"
    _git(["init", "--quiet", str(lib)], cwd=repo)
    first = _commit_in(lib, "inside.txt", "tracked\n")
    _git(["add", "lib"], cwd=repo)
    _git([*_IDENTITY, "commit", "--quiet", "-m", "chore: embedded"], cwd=repo)
    _git(["checkout", "--quiet", "-b", "target"], cwd=repo)
    _commit_in(lib, "more.txt", "tracked\n")
    _git(["add", "lib"], cwd=repo)
    _git([*_IDENTITY, "commit", "--quiet", "-m", "chore: move"], cwd=repo)
    _git(["checkout", "--quiet", "work"], cwd=repo)
    _git(["checkout", "--quiet", first], cwd=lib)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    (lib / "inside.txt").write_text(_MINE)
    before = _everything_in(lib)

    result = _switch_to_target(repo)

    assert result.returncode == 0, result.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"
    assert _everything_in(lib) == before


# --- a hook that fails after the switch to the main branch ------------------------


@pytest.mark.parametrize("fallback", ["detach", "create-branch", "allow"])
def test_the_message_says_what_a_new_run_does_when_the_target_is_the_main_branch(repo, fallback):
    _git(["branch", "main"], cwd=repo)
    (repo / ".artalized").mkdir()
    (repo / ".artalized" / "config.json").write_text(
        json.dumps({"mainline_commit_guard_fallback": fallback})
    )
    _install_hook(repo, "post-checkout", _FAILING_HOOK)
    (repo / "seed.txt").write_text("seed\nchanged\n")

    result = _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": "main"}),
        check=False,
    )

    goes_on = "to go on, which keeps the commit off 'main'"
    if fallback == "allow":
        goes_on = "to commit on 'main'"
    assert result.returncode == 1, result.stdout
    assert result.stderr.endswith(
        f"Run commit again {goes_on}, or go back with 'git switch work'.\n"
    ), result.stderr


def test_a_clean_submodule_that_is_already_where_the_switch_takes_it_is_not_refused(repo, tmp_path):
    lib = _submodule_that_the_target_moves(repo, tmp_path)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    moves_to = _git(["rev-parse", "target:lib"], cwd=repo).stdout.strip()
    _git(["checkout", "--quiet", moves_to], cwd=lib)

    result = _run(
        [_script("check-preconditions.sh")],
        cwd=repo,
        input_text=json.dumps({"target_branch": "target"}),
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert _git(["branch", "--show-current"], cwd=repo).stdout.strip() == "target"
    assert _git(["rev-parse", "HEAD"], cwd=lib).stdout.strip() == moves_to


def test_a_file_in_the_folder_of_a_moved_submodule_without_a_repository_stops_the_switch(
    repo, tmp_path
):
    lib = _submodule_that_the_target_moves(repo, tmp_path)
    _git(["config", "submodule.recurse", "true"], cwd=repo)
    shutil.rmtree(lib)
    lib.mkdir()
    # The file is the same in both commits, and git still writes it.
    (lib / "inside.txt").write_text(_MINE)

    result = _switch_to_target(repo)

    _assert_refused_for_submodule_work(result, repo, "lib/inside.txt")
    assert (lib / "inside.txt").read_text() == _MINE
