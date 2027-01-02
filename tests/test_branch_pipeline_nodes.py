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

"""The write path's node scripts, driven against a real fixture repository.

Every node is spawned exactly as the engine spawns it -- a real subprocess with
its resolved inputs in the file the engine names -- so what is covered here is the behaviour the
platform gets, not a re-implementation of it. No server and no Artalized
checkout is involved.
"""

import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import fixture_repository
import pytest

PACK_ROOT = Path(__file__).resolve().parents[1]

CLEAN_TASK = "task/clean-widget"
CONFLICTING_TASK = "task/login-form"
MILESTONE = "milestone/v2-auth"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A workspace whose root is itself the repository the pack reads."""
    return fixture_repository.build(tmp_path / "workspace")


def node(name: str, script: str) -> Path:
    """Return the path of one node script as the engine would spawn it."""
    return PACK_ROOT / "nodes" / name / "scripts" / script


def run_node(
    script: Path,
    workspace: Path,
    payload: dict[str, Any],
    environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Spawn one node script in *workspace* with *payload* as its input file."""
    with tempfile.TemporaryDirectory() as scratch:
        input_file = Path(scratch) / "input.json"
        input_file.write_text(json.dumps(payload))
        inherited = os.environ if environment is None else environment
        return subprocess.run(
            [str(script)],
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            env={**inherited, "ARTALIZED_INPUT_FILE": str(input_file)},
        )


def precheck(workspace: Path, branch: str, direction: str) -> dict[str, Any]:
    """Return the precheck node's typed outputs for one branch and direction."""
    with tempfile.TemporaryDirectory() as scratch:
        output_file = Path(scratch) / "output.json"
        completed = run_node(
            node("precheck", "precheck.py"),
            workspace,
            {"branch_id": branch, "direction": direction},
            {**os.environ, "ARTALIZED_OUTPUT_FILE": str(output_file)},
        )
        assert completed.returncode == 0, completed.stderr
        return json.loads(output_file.read_text())


def head_of(workspace: Path, branch: str) -> str:
    """Return the commit *branch* points at."""
    return subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", branch],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def checked_out(workspace: Path) -> str:
    """Return the branch the workspace has checked out."""
    return subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def write_override(workspace: Path, override: dict[str, Any]) -> None:
    """Write the workspace's pack-configuration override."""
    directory = workspace / ".artalized"
    directory.mkdir(exist_ok=True)
    (directory / "branch-ops.json").write_text(json.dumps(override))


@pytest.fixture
def repository(workspace: Path) -> Path:
    """The fixture repository, carrying both a clean and a conflicting task."""
    fixture_repository.add_clean_task(workspace)
    return workspace


def test_precheck_resolves_the_integration_from_topology(repository: Path) -> None:
    outputs = precheck(repository, CLEAN_TASK, "integrate")
    plan = json.loads(outputs["plan"])
    assert plan["parent"] == MILESTONE
    assert plan["strategy"] == "squash"
    assert (plan["source"], plan["target"]) == (CLEAN_TASK, MILESTONE)
    assert plan["operation"] == "squash"


def test_precheck_reverses_source_and_target_for_an_update(repository: Path) -> None:
    plan = json.loads(precheck(repository, CLEAN_TASK, "update")["plan"])
    assert (plan["source"], plan["target"]) == (MILESTONE, CLEAN_TASK)
    # An update never squashes: it would rewrite history the branch shares.
    assert plan["operation"] == "merge"


def refused_precheck(workspace: Path, branch: str, direction: str) -> str:
    """Return what the precheck says when it refuses."""
    completed = run_node(
        node("precheck", "precheck.py"), workspace, derived_inputs(branch, direction)
    )
    assert completed.returncode == 1, completed.stdout
    return completed.stderr


def add_worktree(workspace: Path, branch: str) -> Path:
    """Open *branch* in a linked worktree inside the workspace."""
    directory = workspace / ".worktrees" / branch.replace("/", "-")
    fixture_repository.git(workspace, "worktree", "add", "--quiet", str(directory), branch)
    return directory


def test_precheck_refuses_a_conflict_and_names_the_file(repository: Path) -> None:
    message = refused_precheck(repository, CONFLICTING_TASK, "integrate")
    assert f"{CONFLICTING_TASK} and {MILESTONE} conflict in history.txt" in message


def test_precheck_refuses_uncommitted_changes_in_the_worktree_it_would_write(repository: Path) -> None:
    worktree = add_worktree(repository, CLEAN_TASK)
    (worktree / "history.txt").write_text("uncommitted\n")
    message = refused_precheck(repository, CLEAN_TASK, "update")
    assert "uncommitted changes" in message
    assert str(worktree) in message


def test_precheck_refuses_a_worktree_that_is_gone(repository: Path) -> None:
    shutil.rmtree(add_worktree(repository, CLEAN_TASK))
    assert "git worktree prune" in refused_precheck(repository, CLEAN_TASK, "update")


def test_precheck_writes_nothing_to_the_repository(repository: Path) -> None:
    before = head_of(repository, MILESTONE)
    refused_precheck(repository, CONFLICTING_TASK, "integrate")
    assert head_of(repository, MILESTONE) == before


@pytest.mark.parametrize(
    "branch, direction",
    [("task/does-not-exist", "integrate"), ("master", "integrate"), (CLEAN_TASK, "sideways")],
)
def test_precheck_fails_on_an_unresolvable_operation(repository: Path, branch: str, direction: str) -> None:
    completed = run_node(
        node("precheck", "precheck.py"),
        repository,
        {"branch_id": branch, "direction": direction},
    )
    assert completed.returncode == 1
    assert "precheck:" in completed.stderr


def test_run_tests_passes_when_no_suite_is_configured(repository: Path) -> None:
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    completed = run_node(node("run-tests", "run-tests.py"), repository, {"plan": plan})
    assert completed.returncode == 0
    assert "no test suite is configured" in completed.stdout


def test_run_tests_runs_the_configured_command(repository: Path) -> None:
    write_override(repository, {"testCommand": "echo suite-ran"})
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    completed = run_node(node("run-tests", "run-tests.py"), repository, {"plan": plan})
    assert completed.returncode == 0
    assert "suite-ran" in completed.stdout


def test_run_tests_reports_a_failing_suite(repository: Path) -> None:
    write_override(repository, {"testCommand": "exit 3"})
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    completed = run_node(node("run-tests", "run-tests.py"), repository, {"plan": plan})
    assert completed.returncode == 3


def described_change(workspace: Path, branch: str, direction: str) -> str:
    """Return the text that the review would get."""
    with tempfile.TemporaryDirectory() as scratch:
        output_file = Path(scratch) / "output.json"
        completed = run_node(
            node("describe-change", "describe-change.py"),
            workspace,
            {"branch_id": branch, "direction": direction},
            {**os.environ, "ARTALIZED_OUTPUT_FILE": str(output_file)},
        )
        assert completed.returncode == 0, completed.stderr
        return json.loads(output_file.read_text())["changes"]


def test_the_review_gets_the_commits_and_the_diff(repository: Path) -> None:
    text = described_change(repository, CLEAN_TASK, "integrate")
    assert "integrate task/clean-widget -> milestone/v2-auth" in text
    assert "Widget scaffold (Fixture Author)" in text
    assert "+Widget states" in text
    assert "No test suite is configured" in text
    assert "Milestone notes" not in text


def test_a_branch_named_like_a_folder_is_described(repository: Path) -> None:
    (repository / CLEAN_TASK).mkdir(parents=True)
    text = described_change(repository, CLEAN_TASK, "integrate")
    assert "+Widget states" in text


def test_an_update_describes_what_the_parent_brings(repository: Path) -> None:
    write_override(repository, {"testCommand": "true"})
    text = described_change(repository, CLEAN_TASK, "update")
    assert "+Milestone notes" in text
    assert "+Widget states" not in text
    assert "test suite passed" in text


def test_files_that_both_branches_changed_are_named(repository: Path) -> None:
    text = described_change(repository, CONFLICTING_TASK, "update")
    assert "Files that task/login-form changed too (1)\n\n- history.txt" in text


def test_a_diff_that_is_too_large_names_the_files_it_leaves_out(repository: Path) -> None:
    git_output(repository, "checkout", "--quiet", CLEAN_TASK)
    (repository / "a large file.txt").write_text("generated line\n" * 20_000)
    (repository / "latin.txt").write_bytes(b"caf\xe9\n")
    git_output(repository, "add", ".")
    git_output(repository, "commit", "--quiet", "--message", "Add files")
    text = described_change(repository, CLEAN_TASK, "integrate")
    assert "too large (1)\n\n- a large file.txt" in text
    assert "generated line" not in text
    assert "+Widget states" in text
    assert "+caf" in text


def test_the_description_fits_in_one_command_line_argument(repository: Path) -> None:
    git_output(repository, "checkout", "--quiet", CLEAN_TASK)
    for number in range(400):
        (repository / f"{number:03}-{'é' * 100}.txt").write_text("é" * 500 + "\n")
    git_output(repository, "add", ".")
    git_output(repository, "commit", "--quiet", "--message", "Add many files")
    text = described_change(repository, CLEAN_TASK, "integrate")
    assert "Files changed (401)" in text
    assert "- and 3" in text
    # Linux allows 128 KiB; the instructions around this text need some of it.
    assert len(text.encode()) < 105_000


def derived_inputs(branch: str, direction: str) -> dict[str, Any]:
    """Return the inputs every node past the precheck is handed by the pipeline."""
    return {"branch_id": branch, "direction": direction}


@pytest.mark.parametrize(
    "branch, payload_extra, expected",
    [
        (CLEAN_TASK, {"confidence": "0.95"}, "autonomous"),
        (CLEAN_TASK, {"confidence": "0.80"}, "autonomous"),
        (CLEAN_TASK, {"confidence": "0.42"}, "escalate"),
        (CLEAN_TASK, {"confidence": "0.42", "approval": "when_unsure"}, "escalate"),
        (CLEAN_TASK, {"confidence": "0.99", "approval": "always"}, "escalate"),
        (CLEAN_TASK, {"confidence": "0.42", "approval": "never"}, "autonomous"),
        (CLEAN_TASK, {"review": "not json at all", "approval": "never"}, "autonomous"),
        (CLEAN_TASK, {"confidence": ""}, "escalate"),
        (CLEAN_TASK, {"review": '{"confidence": "0.91", "summary": "fine"}'}, "autonomous"),
        (CLEAN_TASK, {"review": '{"confidence": "0.11", "summary": "risky"}'}, "escalate"),
        (CLEAN_TASK, {"review": "not json at all"}, "escalate"),
        # An agent's output channel is its transcript: the review is the last
        # object in it, whatever it said on the way there.
        (CLEAN_TASK, {"review": 'Reviewing...\n{"confidence": "0.93", "summary": "ok"}\n'}, "autonomous"),
        (CLEAN_TASK, {"review": '{"confidence": "0.99"} then {"confidence": "0.20"}'}, "escalate"),
        (CLEAN_TASK, {}, "escalate"),
    ],
)
def test_confidence_gate_routes_on_threshold_and_approval(repository: Path, branch: str, payload_extra: dict[str, Any], expected: str) -> None:
    payload = derived_inputs(branch, "integrate")
    payload.update(payload_extra)
    completed = run_node(node("confidence-gate", "confidence-gate.py"), repository, payload)
    assert completed.returncode == 0
    assert completed.stdout.strip().splitlines()[-1] == expected


@pytest.mark.parametrize("approval", ["when_unsure", "always", "never"])
def test_confidence_gate_never_passes_a_conflict_on(repository: Path, approval: str) -> None:
    payload = {**derived_inputs(CONFLICTING_TASK, "integrate"), "confidence": "0.99", "approval": approval}
    completed = run_node(node("confidence-gate", "confidence-gate.py"), repository, payload)
    assert completed.returncode == 1
    assert "conflict" in completed.stderr


def test_confidence_gate_refuses_an_unknown_approval_mode(repository: Path) -> None:
    payload = {**derived_inputs(CLEAN_TASK, "integrate"), "confidence": "0.99", "approval": "sometimes"}
    completed = run_node(node("confidence-gate", "confidence-gate.py"), repository, payload)
    assert completed.returncode == 1
    assert "sometimes" in completed.stderr


def test_confidence_gate_derives_the_plan_without_the_prechecks_output(repository: Path) -> None:
    payload = derived_inputs(CLEAN_TASK, "integrate")
    payload["confidence"] = "0.95"
    completed = run_node(node("confidence-gate", "confidence-gate.py"), repository, payload)
    assert completed.returncode == 0
    assert f"integrate {CLEAN_TASK} -> {MILESTONE} as squash" in completed.stdout


def test_confidence_gate_fails_on_an_unresolvable_operation(repository: Path) -> None:
    completed = run_node(
        node("confidence-gate", "confidence-gate.py"),
        repository,
        derived_inputs("task/does-not-exist", "integrate"),
    )
    assert completed.returncode == 1
    assert "does not exist" in completed.stderr


def test_confidence_gate_honours_the_workspace_threshold(repository: Path) -> None:
    write_override(repository, {"confidenceThreshold": 0.3})
    payload = derived_inputs(CLEAN_TASK, "integrate")
    payload["confidence"] = "0.42"
    completed = run_node(node("confidence-gate", "confidence-gate.py"), repository, payload)
    assert completed.stdout.strip().splitlines()[-1] == "autonomous"


def test_integrate_squashes_the_task_onto_its_milestone(repository: Path) -> None:
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    before_milestone = head_of(repository, MILESTONE)
    before_task = head_of(repository, CLEAN_TASK)

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 0, completed.stderr
    assert head_of(repository, MILESTONE) != before_milestone
    # A squash lands exactly one commit and leaves the task branch alone.
    assert head_of(repository, CLEAN_TASK) == before_task
    assert checked_out(repository) == "master"
    landed = subprocess.run(
        ["git", "-C", str(repository), "rev-list", "--count", f"{before_milestone}..{MILESTONE}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert landed == "1"


def test_integrate_updates_the_task_from_its_milestone(repository: Path) -> None:
    plan = precheck(repository, CLEAN_TASK, "update")["plan"]
    before = head_of(repository, CLEAN_TASK)

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 0, completed.stderr
    assert head_of(repository, CLEAN_TASK) != before
    behind = subprocess.run(
        ["git", "-C", str(repository), "rev-list", "--count", f"{CLEAN_TASK}..{MILESTONE}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert behind == "0"


def test_integrate_fails_and_restores_the_checkout_on_a_conflict(repository: Path) -> None:
    before = head_of(repository, MILESTONE)

    completed = run_node(
        node("apply-integration", "apply-integration.py"),
        repository,
        {"gate": "proceed", **derived_inputs(CONFLICTING_TASK, "integrate")},
    )

    assert completed.returncode == 1
    assert head_of(repository, MILESTONE) == before
    assert checked_out(repository) == "master"
    assert not (repository / ".git" / "MERGE_HEAD").exists()


def test_integrate_derives_the_plan_from_the_trigger_inputs(repository: Path) -> None:
    before = head_of(repository, MILESTONE)

    completed = run_node(
        node("apply-integration", "apply-integration.py"),
        repository,
        {"gate": "autonomous", **derived_inputs(CLEAN_TASK, "integrate")},
    )

    assert completed.returncode == 0, completed.stderr
    assert head_of(repository, MILESTONE) != before


def test_integrate_ignores_untracked_files(repository: Path) -> None:
    """An Artalized workspace always carries an untracked `.artalized/`."""
    (repository / ".artalized").mkdir(exist_ok=True)
    (repository / ".artalized" / "marker.json").write_text("{}")
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 0, completed.stderr


def test_integrate_refuses_a_dirty_worktree(repository: Path) -> None:
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    (repository / "history.txt").write_text("uncommitted\n")

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 1
    assert "uncommitted changes" in completed.stderr


def test_integrate_failure_keeps_untracked_workspace_files(repository: Path) -> None:
    """The failure path unwinds tracked state only.

    An Artalized workspace carries an untracked `.artalized/` -- the engine's own
    execution context for the very run that is failing -- and the operator may
    carry untracked work beside it. The clean check admits both, so the recovery
    must not erase them.
    """
    (repository / ".artalized").mkdir(exist_ok=True)
    (repository / ".artalized" / "state.db").write_text("engine state")
    (repository / "scratch-notes.md").write_text("untracked user work")

    completed = integrate(repository, CONFLICTING_TASK, "integrate")

    assert completed.returncode == 1
    assert (repository / ".artalized" / "state.db").read_text() == "engine state"
    assert (repository / "scratch-notes.md").read_text() == "untracked user work"


def set_task_strategy(workspace: Path, strategy: str) -> None:
    """Override the workspace's topology so a task integrates by *strategy*.

    The packaged rules declare no rebase type, so the strategy is reachable only
    through a workspace override -- which is exactly how an operator reaches it.
    """
    packaged = json.loads((PACK_ROOT / "scripts" / "topology.json").read_text())
    for entry in packaged["types"]:
        if entry["id"] == "task":
            entry["strategy"] = strategy
    write_override(workspace, {"types": packaged["types"]})


def write_hook(repository: Path, name: str, body: str) -> None:
    """Install one git hook in *repository*, executable as git requires."""
    hook = repository / ".git" / "hooks" / name
    hook.write_text(f"#!/bin/sh\n{body}\n")
    hook.chmod(0o755)


def test_integrate_rebases_the_task_and_fast_forwards_its_milestone(repository: Path) -> None:
    set_task_strategy(repository, "rebase")
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    assert json.loads(plan)["operation"] == "rebase"
    before_milestone = head_of(repository, MILESTONE)

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 0, completed.stderr
    # A rebase integrate lands as a fast-forward: the milestone ends at the task.
    assert head_of(repository, MILESTONE) == head_of(repository, CLEAN_TASK)
    assert head_of(repository, MILESTONE) != before_milestone
    assert checked_out(repository) == "master"


def test_integrate_restores_the_source_branch_when_the_rebase_cannot_land(repository: Path) -> None:
    """A rebase integrate is all-or-nothing, as the node's failure contract says.

    The hook moves the milestone the moment the rebase completes -- the race a
    concurrent push or watch produces -- so the fast-forward that follows is
    refused after the source branch has already been rewritten.
    """
    set_task_strategy(repository, "rebase")
    write_hook(
        repository,
        "post-rewrite",
        f'moved=$(git commit-tree "{MILESTONE}^{{tree}}" -p {MILESTONE} -m "concurrent move")\n'
        f"git update-ref refs/heads/{MILESTONE} \"$moved\"",
    )
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    before_task = head_of(repository, CLEAN_TASK)

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 1
    assert head_of(repository, CLEAN_TASK) == before_task
    assert checked_out(repository) == "master"


def test_integrate_names_the_branch_it_could_not_restore(repository: Path) -> None:
    """A recovery that does not land is reported as such, not as a plain failure.

    The `reference-transaction` hook rejects exactly the update that puts the
    rewritten source back, so the fast-forward fails (as above) and the restore
    fails after it. The run must not report only 'the integration failed' while
    the caller's branch is left durably rewritten.
    """
    set_task_strategy(repository, "rebase")
    before_task = head_of(repository, CLEAN_TASK)
    write_hook(
        repository,
        "post-rewrite",
        f'moved=$(git commit-tree "{MILESTONE}^{{tree}}" -p {MILESTONE} -m "concurrent move")\n'
        f"git update-ref refs/heads/{MILESTONE} \"$moved\"",
    )
    write_hook(
        repository,
        "reference-transaction",
        'test "$1" = prepared || exit 0\n'
        "while read -r old new ref; do\n"
        f'  if [ "$ref" = "refs/heads/{CLEAN_TASK}" ] && [ "$new" = "{before_task}" ]; then\n'
        "    exit 1\n"
        "  fi\n"
        "done\n",
    )
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 1
    assert "could not be restored" in completed.stderr
    assert CLEAN_TASK in completed.stderr
    assert before_task in completed.stderr
    # The branch really is left rewritten -- which is why it had to be named.
    assert head_of(repository, CLEAN_TASK) != before_task


def test_integrate_restores_the_branch_even_when_the_checkout_cannot_land(repository: Path) -> None:
    """A recovery step that fails does not cancel the steps beside it.

    The hook moves the milestone (refusing the fast-forward, as above) and also
    deletes the branch the run was found on, so the recovery's checkout cannot
    land. The rewritten source branch must still be put back -- nothing prevented
    it -- and the operator must be told where the workspace was left.
    """
    set_task_strategy(repository, "rebase")
    before_task = head_of(repository, CLEAN_TASK)
    write_hook(
        repository,
        "post-rewrite",
        f'moved=$(git commit-tree "{MILESTONE}^{{tree}}" -p {MILESTONE} -m "concurrent move")\n'
        f'git update-ref refs/heads/{MILESTONE} "$moved"\n'
        "git update-ref -d refs/heads/master",
    )
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 1
    assert "could not be restored" in completed.stderr
    assert "expected 'master'" in completed.stderr
    # The branch restore was attempted regardless, and it landed.
    assert head_of(repository, CLEAN_TASK) == before_task


def test_integrate_reports_a_lock_path_it_cannot_open(repository: Path) -> None:
    """An unopenable lock path is a pack-level error, never a traceback."""
    write_lock_path(repository).mkdir()
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 1
    assert "Traceback" not in completed.stderr
    assert "the workspace write lock could not be opened" in completed.stderr


def write_lock_path(repository: Path) -> Path:
    """Return the workspace's supervised-write lock file."""
    return repository / ".git" / "branch-ops-write.lock"


@contextlib.contextmanager
def hold_write_lock(repository: Path, record: str | None) -> Iterator[None]:
    """Hold the workspace write lock the way a running write node holds it.

    *record* is the lock file's content while it is held, so a test can drive the
    exact window in which a holder exists but has written nothing yet.
    """
    descriptor = os.open(write_lock_path(repository), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(descriptor, 0)
        if record is not None:
            os.write(descriptor, record.encode("utf-8"))
        yield
    finally:
        os.close(descriptor)


def write_lock_is_held(repository: Path) -> bool:
    """Report whether some process holds the workspace write lock right now."""
    path = write_lock_path(repository)
    if not path.is_file():
        return False
    descriptor = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(descriptor)
    return False


def test_a_second_supervised_write_refuses_while_another_holds_the_workspace(repository: Path) -> None:
    """Two runs against one working tree serialize; the second refuses outright.

    The engine's run lane does not exclude them -- it is keyed per pipeline, so
    an integrate run and an update run are concurrent by ordinary use -- so the
    exclusion is the pack's own. The hook holds the first run inside its write
    long enough for the second to arrive while it is in flight.
    """
    write_hook(repository, "pre-commit", "sleep 3")
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    before_milestone = head_of(repository, MILESTONE)
    holder: dict[str, subprocess.CompletedProcess] = {}

    def drive() -> None:
        holder["completed"] = run_node(
            node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"}
        )

    worker = threading.Thread(target=drive)
    worker.start()
    deadline = time.time() + 10
    while not write_lock_is_held(repository) and time.time() < deadline:
        time.sleep(0.02)
    assert write_lock_is_held(repository), "the first write took no workspace lock"

    second = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert second.returncode == 1
    assert "another supervised write is in progress" in second.stderr
    worker.join(timeout=30)
    assert holder["completed"].returncode == 0, holder["completed"].stderr
    # The refused run wrote nothing: only the holder's single squash landed.
    landed = subprocess.run(
        ["git", "-C", str(repository), "rev-list", "--count", f"{before_milestone}..{MILESTONE}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert landed == "1"
    assert not write_lock_is_held(repository)


def test_a_stale_write_lock_does_not_wedge_the_workspace(repository: Path) -> None:
    """A node killed mid-write leaves its lock file behind; the next writer takes it.

    The lock is the advisory lock on the descriptor, which the kernel drops when
    the holder dies, so a leftover file naming a long-gone process is not a
    holder at all -- there is no liveness heuristic to consult.
    """
    write_lock_path(repository).write_text(json.dumps({"pid": 2 ** 30, "description": "a killed run"}))
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    before_milestone = head_of(repository, MILESTONE)

    completed = run_node(node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"})

    assert completed.returncode == 0, completed.stderr
    assert head_of(repository, MILESTONE) != before_milestone
    assert not write_lock_is_held(repository)


@pytest.mark.parametrize("record", [None, '{"pid": 1', '{"pid": 1, "description": "a live run"}'])
def test_a_holder_that_recorded_nothing_yet_still_excludes_the_next_write(
    repository: Path, record: str | None
) -> None:
    """A held lock excludes, whatever its file happens to contain at the time.

    A holder writes its record after it has been granted the lock, so there is a
    window in which the lock is held and the file is empty or half-written.
    Ownership is never inferred from that content: an unreadable record costs the
    refusal its detail, never the exclusion.
    """
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    before_milestone = head_of(repository, MILESTONE)

    with hold_write_lock(repository, record):
        completed = run_node(
            node("apply-integration", "apply-integration.py"), repository, {"plan": plan, "gate": "autonomous"}
        )

    assert completed.returncode == 1
    assert "another supervised write is in progress" in completed.stderr
    assert head_of(repository, MILESTONE) == before_milestone


def integrate(workspace: Path, branch: str, direction: str) -> subprocess.CompletedProcess:
    """Run the integrate node as the pipeline does."""
    return run_node(
        node("apply-integration", "apply-integration.py"),
        workspace,
        {"gate": "autonomous", **derived_inputs(branch, direction)},
    )


def git_output(directory: Path, *arguments: str) -> str:
    """Return what one git command prints in *directory*."""
    return subprocess.run(
        ["git", "-C", str(directory), *arguments], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_update_writes_a_branch_where_its_worktree_is(repository: Path, strategy: str) -> None:
    set_task_strategy(repository, strategy)
    worktree = add_worktree(repository, CLEAN_TASK)
    # The main checkout takes no part, so work in progress there may stay.
    (repository / "history.txt").write_text("work in progress\n")

    completed = integrate(repository, CLEAN_TASK, "update")

    assert completed.returncode == 0, completed.stderr
    assert git_output(repository, "rev-list", "--count", f"{CLEAN_TASK}..{MILESTONE}") == "0"
    assert checked_out(worktree) == CLEAN_TASK
    assert (worktree / "milestone.txt").is_file()
    assert git_output(worktree, "status", "--porcelain") == ""
    assert checked_out(repository) == "master"
    assert (repository / "history.txt").read_text() == "work in progress\n"


@pytest.mark.parametrize("strategy", ["squash", "merge", "rebase"])
@pytest.mark.parametrize("opened", [(CLEAN_TASK,), (MILESTONE,), (CLEAN_TASK, MILESTONE)])
def test_integrate_writes_branches_where_their_worktrees_are(repository: Path, strategy: str, opened: tuple[str, ...]) -> None:
    set_task_strategy(repository, strategy)
    worktrees = {branch: add_worktree(repository, branch) for branch in opened}
    before = head_of(repository, MILESTONE)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 0, completed.stderr
    assert head_of(repository, MILESTONE) != before
    assert git_output(repository, "show", f"{MILESTONE}:widget.txt")
    assert checked_out(repository) == "master"
    for branch, worktree in worktrees.items():
        assert checked_out(worktree) == branch
        assert git_output(worktree, "status", "--porcelain") == ""


def test_a_failed_write_in_a_worktree_is_undone_there_only(repository: Path) -> None:
    worktree = add_worktree(repository, CONFLICTING_TASK)
    (repository / "history.txt").write_text("work in progress\n")
    before = head_of(repository, CONFLICTING_TASK)

    completed = integrate(repository, CONFLICTING_TASK, "update")

    assert completed.returncode == 1
    assert head_of(repository, CONFLICTING_TASK) == before
    assert git_output(worktree, "status", "--porcelain") == ""
    assert (repository / "history.txt").read_text() == "work in progress\n"


def test_a_source_rebased_in_a_worktree_is_put_back_when_the_target_fails(repository: Path) -> None:
    set_task_strategy(repository, "rebase")
    worktree = add_worktree(repository, CLEAN_TASK)
    before = head_of(repository, CLEAN_TASK)
    # An untracked file in the way of the fast-forward, which git will not overwrite.
    (add_worktree(repository, MILESTONE) / "widget.txt").write_text("mine\n")

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1
    assert head_of(repository, CLEAN_TASK) == before
    assert git_output(worktree, "status", "--porcelain") == ""


def test_escalate_raises_a_request_and_leaves_the_branches_alone(repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dialog = tmp_path / "dialog"
    dialog.mkdir()
    before = head_of(repository, MILESTONE)

    result: dict[str, subprocess.CompletedProcess] = {}

    def drive() -> None:
        result["completed"] = run_node(
            node("escalate", "escalate.py"),
            repository,
            {"gate": "escalate", "approval": "always", **derived_inputs(CLEAN_TASK, "integrate")},
            environment={"PATH": "/usr/bin:/bin", "ARTALIZED_DIALOG_DIR": str(dialog)},
        )

    worker = threading.Thread(target=drive)
    worker.start()

    request_file = dialog / "request.json"
    deadline = time.time() + 10
    while not request_file.is_file() and time.time() < deadline:
        time.sleep(0.05)
    assert request_file.is_file(), "the node raised no human-in-the-loop request"
    request = json.loads(request_file.read_text())
    assert request["type"] == "choice"
    assert request["choices"] == ["proceed", "abort"]
    assert "ask for approval every time" in request["prompt"]
    # The request is outstanding and nothing has been written.
    assert worker.is_alive()
    assert head_of(repository, MILESTONE) == before

    (dialog / "response.json").write_text(json.dumps({"response": "abort"}))
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert result["completed"].returncode == 0
    assert result["completed"].stdout.strip().splitlines()[-1] == "abort"
    assert head_of(repository, MILESTONE) == before


def test_escalate_routes_the_proceed_answer(repository: Path, tmp_path: Path) -> None:
    dialog = tmp_path / "dialog"
    dialog.mkdir()
    result: dict[str, subprocess.CompletedProcess] = {}

    def drive() -> None:
        result["completed"] = run_node(
            node("escalate", "escalate.py"),
            repository,
            {"gate": "escalate", **derived_inputs(CLEAN_TASK, "integrate")},
            environment={"PATH": "/usr/bin:/bin", "ARTALIZED_DIALOG_DIR": str(dialog)},
        )

    worker = threading.Thread(target=drive)
    worker.start()
    deadline = time.time() + 10
    while not (dialog / "request.json").is_file() and time.time() < deadline:
        time.sleep(0.05)
    prompt = json.loads((dialog / "request.json").read_text())["prompt"]
    assert "did not clear the pack's configured threshold" in prompt
    (dialog / "response.json").write_text(json.dumps({"response": "proceed"}))
    worker.join(timeout=10)

    assert result["completed"].stdout.strip().splitlines()[-1] == "proceed"
    # The engine deletes nothing; the node consumes its own response file.
    assert not (dialog / "response.json").exists()


def test_escalate_without_a_dialog_channel_fails(repository: Path) -> None:
    completed = run_node(
        node("escalate", "escalate.py"),
        repository,
        derived_inputs(CLEAN_TASK, "integrate"),
        environment={"PATH": "/usr/bin:/bin"},
    )
    assert completed.returncode == 1
    assert "interactive" in completed.stderr


def test_push_reports_that_publishing_is_not_enabled(repository: Path) -> None:
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    completed = run_node(node("push", "push.py"), repository, {"plan": plan})
    assert completed.returncode == 0
    assert "not enabled" in completed.stdout


def test_push_reports_a_missing_remote(repository: Path) -> None:
    write_override(repository, {"publishEnabled": True})
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    completed = run_node(node("push", "push.py"), repository, {"plan": plan})
    assert completed.returncode == 0
    assert "no remote named 'origin'" in completed.stdout


def test_push_reports_contention_rather_than_failing_the_landed_integration(
    repository: Path, tmp_path: Path
) -> None:
    """Contention after the write landed is reported, never presented as a failure.

    The integrate node has already landed the write by the time this node runs,
    so failing the run here would have the client roll its optimistic state back
    over a write that did happen.
    """
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repository), "remote", "add", "origin", str(remote)],
        capture_output=True,
        check=True,
    )
    write_override(repository, {"publishEnabled": True})
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    with hold_write_lock(repository, '{"pid": 1, "description": "another write"}'):
        completed = run_node(node("push", "push.py"), repository, {"plan": plan})

    assert completed.returncode == 0, completed.stderr
    assert "the integration stays on local refs" in completed.stdout
    assert "another supervised write is in progress" in completed.stdout


def test_push_publishes_the_ref_it_resolved_under_the_lock(repository: Path, tmp_path: Path) -> None:
    """The sha read under the lock is what lands on the remote."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repository), "remote", "add", "origin", str(remote)],
        capture_output=True,
        check=True,
    )
    write_override(repository, {"publishEnabled": True})
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    completed = run_node(node("push", "push.py"), repository, {"plan": plan})

    assert completed.returncode == 0, completed.stderr
    assert head_of(remote, MILESTONE) == head_of(repository, MILESTONE)
    # The slot is released before the network round trip, never held across it.
    assert not write_lock_is_held(repository)


def publishing_repository(repository: Path, remote: Path) -> None:
    """Give *repository* an enabled publish against the bare *remote*."""
    subprocess.run(["git", "init", "--bare", str(remote)], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repository), "remote", "add", "origin", str(remote)],
        capture_output=True,
        check=True,
    )
    write_override(repository, {"publishEnabled": True})


def test_push_reports_a_remote_that_rejects_the_publish(repository: Path, tmp_path: Path) -> None:
    """A refused publish is reported, never failed.

    The integration has already landed on local refs by the time this node runs,
    so a run failed here would have the client roll its optimistic state back
    over a write that did happen -- the harm the reported outcome exists to
    avoid, reached through the ordinary door of a remote that refuses.
    """
    remote = tmp_path / "remote.git"
    publishing_repository(repository, remote)
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'refused by policy' >&2\nexit 1\n")
    hook.chmod(0o755)
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    completed = run_node(node("push", "push.py"), repository, {"plan": plan})

    assert completed.returncode == 0, completed.stderr
    assert "rejected" in completed.stdout
    assert "the integration stays on local refs" in completed.stdout


def test_push_reports_a_remote_that_is_ahead_of_the_resolved_sha(
    repository: Path, tmp_path: Path
) -> None:
    """A non-fast-forward rejection is reported too, after one re-resolved retry.

    The sha is read under the write slot and published with the slot released, so
    a supervised run that lands in that interval leaves this one publishing a
    stale sha. The retry covers that race; a remote genuinely ahead is refused
    both times and is then reported rather than failed.
    """
    remote = tmp_path / "remote.git"
    publishing_repository(repository, remote)
    moved = subprocess.run(
        [
            "git", "-C", str(repository), "commit-tree", f"{MILESTONE}^{{tree}}",
            "-p", MILESTONE, "-m", "the remote moved ahead",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(repository), "push", str(remote), f"{moved}:refs/heads/{MILESTONE}"],
        capture_output=True,
        check=True,
    )
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    completed = run_node(node("push", "push.py"), repository, {"plan": plan})

    assert completed.returncode == 0, completed.stderr
    assert "rejected" in completed.stdout
    assert head_of(remote, MILESTONE) == moved


def test_push_outside_a_git_repository_claims_nothing_about_the_integration(tmp_path: Path) -> None:
    """A workspace the node cannot read is not a successful un-published integration.

    The node never observed a ref, so it must not report the integration as
    sitting on local refs -- a claim it has no evidence for.
    """
    workspace = tmp_path / "not-a-repository"
    workspace.mkdir()
    write_override(workspace, {"publishEnabled": True})

    completed = run_node(
        node("push", "push.py"), workspace, {"plan": {"target": MILESTONE}}
    )

    assert completed.returncode == 0, completed.stderr
    assert "Traceback" not in completed.stderr
    assert "the publish could not be attempted" in completed.stdout
    assert "the integration stays on local refs" not in completed.stdout


def test_push_reports_a_lock_path_it_cannot_open(repository: Path, tmp_path: Path) -> None:
    """An unopenable lock path is reported as a pack-level error, not a traceback."""
    remote = tmp_path / "remote.git"
    publishing_repository(repository, remote)
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    write_lock_path(repository).mkdir()

    completed = run_node(node("push", "push.py"), repository, {"plan": plan})

    assert completed.returncode == 0, completed.stderr
    assert "Traceback" not in completed.stderr
    assert "the workspace write lock could not be opened" in completed.stdout
    assert "the integration stays on local refs" not in completed.stdout


def test_push_reports_a_configuration_it_cannot_read(repository: Path, tmp_path: Path) -> None:
    """An unreadable pack configuration is reported, never a traceback.

    The node's never-fails contract covers every read it makes, not only the
    ones guarded when it was written -- failing here would have the client roll
    its optimistic state back over an integration that did land.
    """
    remote = tmp_path / "remote.git"
    publishing_repository(repository, remote)
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]
    (repository / ".artalized" / "branch-ops.json").write_text("{ this is not json")

    completed = run_node(node("push", "push.py"), repository, {"plan": plan})

    assert completed.returncode == 0, completed.stderr
    assert "Traceback" not in completed.stderr
    assert "the publish could not be attempted" in completed.stdout
    assert "the integration stays on local refs" not in completed.stdout


def test_push_re_resolves_and_republishes_after_a_refused_publish(
    repository: Path, tmp_path: Path
) -> None:
    """The retry re-reads the ref rather than republishing the stale sha.

    The sha is resolved under the write slot and published with the slot
    released, so a supervised run landing in that interval leaves this one
    publishing a sha the remote refuses. The remote here refuses exactly once
    and advances the workspace ref as it does, so only a re-resolved second
    attempt can publish what the workspace now holds.
    """
    remote = tmp_path / "remote.git"
    publishing_repository(repository, remote)
    advanced = subprocess.run(
        [
            "git", "-C", str(repository), "commit-tree", f"{MILESTONE}^{{tree}}",
            "-p", MILESTONE, "-m", "a supervised write landed in the interval",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    marker = tmp_path / "refused-once"
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        f"if [ -f '{marker}' ]; then exit 0; fi\n"
        f"touch '{marker}'\n"
        "unset GIT_DIR GIT_QUARANTINE_PATH GIT_OBJECT_DIRECTORY "
        "GIT_ALTERNATE_OBJECT_DIRECTORIES\n"
        f"git -C '{repository}' update-ref refs/heads/{MILESTONE} {advanced}\n"
        "echo 'refused: non-fast-forward' >&2\n"
        "exit 1\n"
    )
    hook.chmod(0o755)
    plan = precheck(repository, CLEAN_TASK, "integrate")["plan"]

    completed = run_node(node("push", "push.py"), repository, {"plan": plan})

    assert completed.returncode == 0, completed.stderr
    assert marker.exists(), "the first publish was never refused"
    assert "published to" in completed.stdout
    assert advanced[:7] in completed.stdout
    assert head_of(remote, MILESTONE) == advanced


def test_abort_ends_the_run_as_failed(repository: Path) -> None:
    completed = run_node(node("abort", "abort.py"), repository, {"reason": "the suite failed"})
    assert completed.returncode == 1
    assert "the suite failed" in completed.stderr


def git_directory_of(directory: Path) -> Path:
    """Return the git directory of the working tree at *directory*."""
    return Path(git_output(directory, "rev-parse", "--absolute-git-dir"))


def position_of(directory: Path) -> str:
    """Return the branch *directory* is on, or its commit when HEAD is detached."""
    branch = subprocess.run(
        ["git", "-C", str(directory), "symbolic-ref", "--quiet", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return branch or git_output(directory, "rev-parse", "HEAD")


def start_operation(directory: Path, operation: str) -> str:
    """Leave *operation* open in *directory* with no changed file, and return what git keeps for it.

    Each one stops the way it does for a user: a rebase at a failing `exec` step, a
    bisect at its first candidate, a merge before its commit, a cherry-pick on a
    commit that is empty, and a patch series at a patch that does not apply.
    """
    commands = {
        "rebase": [
            ["checkout", "--quiet", "release/1.5"],
            ["rebase", "--exec", "false", "master"],
        ],
        "bisect": [
            ["checkout", "--quiet", "develop"],
            ["bisect", "start"],
            ["bisect", "bad"],
            ["bisect", "good", "master"],
        ],
        "merge": [["merge", "--strategy=ours", "--no-commit", "release/1.5"]],
        "cherry-pick": [
            ["checkout", "--quiet", "-b", "empty-change"],
            ["commit", "--quiet", "--allow-empty", "--message", "Empty change"],
            ["checkout", "--quiet", "-"],
            ["cherry-pick", "empty-change"],
        ],
        "patch series (git am)": [["am", str(directory / ".git" / "login-form.patch")]],
    }
    if operation == "patch series (git am)":
        patch = git_output(directory, "format-patch", "-1", "--stdout", CONFLICTING_TASK)
        (directory / ".git" / "login-form.patch").write_text(patch + "\n")
    for command in commands[operation]:
        subprocess.run(["git", "-C", str(directory), *command], capture_output=True, check=False)
    marker = {
        "rebase": "rebase-merge",
        "bisect": "BISECT_LOG",
        "merge": "MERGE_HEAD",
        "cherry-pick": "CHERRY_PICK_HEAD",
        "patch series (git am)": "rebase-apply",
    }[operation]
    assert (git_directory_of(directory) / marker).exists(), f"no {operation} was left open"
    assert git_output(directory, "status", "--porcelain", "--untracked-files=no") == ""
    return marker


OPERATIONS = ["rebase", "bisect", "merge", "cherry-pick", "patch series (git am)"]


@pytest.mark.parametrize("operation", OPERATIONS)
def test_precheck_refuses_an_operation_in_progress_where_it_would_write(
    repository: Path, operation: str
) -> None:
    marker = start_operation(repository, operation)
    before = position_of(repository)

    message = refused_precheck(repository, CLEAN_TASK, "integrate")

    assert f"a {operation} is in progress in {repository}" in message
    assert "Finish or abort it, then run again" in message
    assert (git_directory_of(repository) / marker).exists()
    assert position_of(repository) == before


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("branch", [CLEAN_TASK, CONFLICTING_TASK])
def test_integrate_leaves_an_operation_that_was_started_after_the_precheck(
    repository: Path, operation: str, branch: str
) -> None:
    """The write looks again, under the write lock: an approval can take hours.

    With the conflicting task the write would fail and clean up after itself,
    which must not end an operation that the run did not start.
    """
    marker = start_operation(repository, operation)
    before = position_of(repository)
    before_milestone = head_of(repository, MILESTONE)

    completed = integrate(repository, branch, "integrate")

    assert completed.returncode == 1
    assert f"a {operation} is in progress in {repository}" in completed.stderr
    assert (git_directory_of(repository) / marker).exists()
    assert position_of(repository) == before
    assert head_of(repository, MILESTONE) == before_milestone


def test_an_operation_in_the_worktree_that_is_written_stops_the_run(repository: Path) -> None:
    worktree = add_worktree(repository, MILESTONE)
    fixture_repository.git(worktree, "merge", "--strategy=ours", "--no-commit", "release/1.5")
    before = head_of(repository, MILESTONE)

    message = refused_precheck(repository, CLEAN_TASK, "integrate")
    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert f"a merge is in progress in {worktree}" in message
    assert completed.returncode == 1
    assert f"a merge is in progress in {worktree}" in completed.stderr
    assert (git_directory_of(worktree) / "MERGE_HEAD").exists()
    assert head_of(repository, MILESTONE) == before


def test_precheck_refuses_a_branch_that_is_being_rebased_in_a_worktree(repository: Path) -> None:
    """A rebase detaches HEAD, so git no longer lists the branch as open there."""
    worktree = add_worktree(repository, CLEAN_TASK)
    subprocess.run(
        ["git", "-C", str(worktree), "rebase", "--exec", "false", f"{CLEAN_TASK}~1"],
        capture_output=True,
        check=False,
    )
    assert (git_directory_of(worktree) / "rebase-merge").exists()

    message = refused_precheck(repository, CLEAN_TASK, "update")

    assert f"a rebase of '{CLEAN_TASK}' is in progress in {worktree}" in message
    assert (git_directory_of(worktree) / "rebase-merge").exists()


def test_an_operation_in_a_working_tree_the_run_does_not_write_in_is_no_obstacle(
    repository: Path,
) -> None:
    add_worktree(repository, CLEAN_TASK)
    marker = start_operation(repository, "merge")

    completed = integrate(repository, CLEAN_TASK, "update")

    assert completed.returncode == 0, completed.stderr
    assert (git_directory_of(repository) / marker).exists()


def test_a_failed_integrate_keeps_an_edit_made_while_it_wrote(repository: Path) -> None:
    """The hook saves a file the moment the run has switched to the milestone.

    That is after the check for uncommitted changes, so only the recovery decides
    whether the edit survives the conflict that follows.
    """
    write_hook(
        repository,
        "post-checkout",
        '[ "$(git symbolic-ref --short HEAD)" = "milestone/v2-auth" ] || exit 0\n'
        "[ -e .git/edited-once ] && exit 0\n"
        "touch .git/edited-once\n"
        'echo "saved while the run wrote" >> milestone.txt',
    )
    before = head_of(repository, MILESTONE)

    completed = integrate(repository, CONFLICTING_TASK, "integrate")

    assert completed.returncode == 1
    assert (repository / "milestone.txt").read_text().endswith("saved while the run wrote\n")
    assert head_of(repository, MILESTONE) == before
    assert not (repository / ".git" / "SQUASH_MSG").exists()
    assert (
        git_output(repository, "status", "--porcelain", "--untracked-files=no") == "M milestone.txt"
    )
    # git will not switch away from the edit, and the run says where it left the workspace.
    assert f"the workspace is left on '{MILESTONE}', expected 'master'" in completed.stderr


def test_a_failed_integrate_keeps_an_edit_that_git_status_does_not_show(repository: Path) -> None:
    fixture_repository.git(repository, "checkout", "--quiet", MILESTONE)
    fixture_repository.git(repository, "update-index", "--assume-unchanged", "milestone.txt")
    (repository / "milestone.txt").write_text("a local edit that git status hides\n")

    completed = integrate(repository, CONFLICTING_TASK, "integrate")

    assert completed.returncode == 1
    assert (repository / "milestone.txt").read_text() == "a local edit that git status hides\n"
    assert checked_out(repository) == MILESTONE


@pytest.mark.parametrize("branch, returncode", [(CLEAN_TASK, 0), (CONFLICTING_TASK, 1)])
def test_integrate_returns_a_detached_workspace_to_its_commit(
    repository: Path, branch: str, returncode: int
) -> None:
    fixture_repository.git(repository, "checkout", "--quiet", "--detach", "develop")
    before = head_of(repository, "HEAD")

    completed = integrate(repository, branch, "integrate")

    assert completed.returncode == returncode, completed.stderr
    assert "could not be restored" not in completed.stderr
    assert checked_out(repository) == "HEAD"
    assert head_of(repository, "HEAD") == before


def test_a_source_put_back_in_a_worktree_keeps_an_edit_made_meanwhile(repository: Path) -> None:
    """The hook moves the milestone, so the fast-forward is refused, and saves a file.

    The task is rebased by then and has to go back to its old commit. That move
    takes the files with it and must keep the one that was edited.
    """
    set_task_strategy(repository, "rebase")
    worktree = add_worktree(repository, CLEAN_TASK)
    before = head_of(repository, CLEAN_TASK)
    write_hook(
        repository,
        "post-rewrite",
        f'moved=$(git commit-tree "{MILESTONE}^{{tree}}" -p {MILESTONE} -m "concurrent move")\n'
        f'git update-ref refs/heads/{MILESTONE} "$moved"\n'
        'echo "saved while the run wrote" >> widget.txt',
    )

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1
    assert head_of(repository, CLEAN_TASK) == before
    assert (worktree / "widget.txt").read_text().endswith("saved while the run wrote\n")
    assert not (worktree / "milestone.txt").exists()


# A formatter that rewrites a file of the merge and then refuses the commit.
REWRITE_AND_REFUSE = 'echo "reformatted" >> widget.txt\nexit 1'


@pytest.mark.parametrize(
    "strategy, hook, record",
    [("squash", "pre-commit", "SQUASH_MSG"), ("merge", "pre-merge-commit", "MERGE_HEAD")],
)
@pytest.mark.parametrize("target_is", ["not_checked_out", "checked_out", "in_a_worktree"])
def test_a_merge_that_cannot_be_taken_back_is_left_and_reported(
    repository: Path, strategy: str, hook: str, record: str, target_is: str
) -> None:
    set_task_strategy(repository, strategy)
    directory = repository
    if target_is == "checked_out":
        fixture_repository.git(repository, "checkout", "--quiet", MILESTONE)
    if target_is == "in_a_worktree":
        directory = add_worktree(repository, MILESTONE)
    write_hook(repository, hook, REWRITE_AND_REFUSE)
    before = head_of(repository, MILESTONE)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1
    assert (
        f"the run's unfinished merge is still there in {directory} (branch '{MILESTONE}')"
        in completed.stderr
    )
    assert f"git -C {directory} reset --hard" in completed.stderr
    assert head_of(repository, MILESTONE) == before
    # The run's files stay with the merge; no other checkout receives them.
    assert checked_out(directory) == MILESTONE
    assert (directory / "widget.txt").read_text().endswith("reformatted\n")
    assert (git_directory_of(directory) / record).exists()
    if target_is == "in_a_worktree":
        assert git_output(repository, "status", "--porcelain", "--untracked-files=no") == ""
    if target_is == "not_checked_out":
        assert f"the workspace is left on '{MILESTONE}', expected 'master'" in completed.stderr

    fixture_repository.git(directory, "reset", "--quiet", "--hard")
    assert git_output(directory, "status", "--porcelain", "--untracked-files=no") == ""
    assert not (git_directory_of(directory) / record).exists()


def test_a_merge_is_reported_when_git_cannot_take_it_back(repository: Path) -> None:
    write_hook(repository, "pre-commit", 'touch "$(git rev-parse --git-dir)/index.lock"\nexit 1')

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1
    assert (
        f"the run's unfinished merge is still there in {repository} (branch '{MILESTONE}')"
        in completed.stderr
    )
    assert "index.lock" in completed.stderr
    assert checked_out(repository) == MILESTONE


DRAFT_TASK = "task/draft-notes"


def add_task_that_conflicts_at_one_commit(repository: Path) -> None:
    """Branch a task whose tip merges cleanly with the milestone but whose rebase conflicts.

    Its first commit adds the file that the milestone added meanwhile, and its
    second removes it again, so only a replay commit by commit meets the clash.
    """
    fixture_repository.git(repository, "checkout", "--quiet", "-b", DRAFT_TASK, f"{MILESTONE}~1")
    (repository / "notes.txt").write_text("Applies cleanly\n")
    fixture_repository.git(repository, "add", "notes.txt")
    fixture_repository.commit_file(repository, "milestone.txt", "Draft notes")
    fixture_repository.git(repository, "rm", "--quiet", "milestone.txt")
    fixture_repository.git(repository, "commit", "--quiet", "--message", "Drop the draft notes")
    fixture_repository.commit_file(repository, "gadget.txt", "Gadget")
    fixture_repository.git(repository, "checkout", "--quiet", "master")
    set_task_strategy(repository, "rebase")


@pytest.mark.parametrize("direction", ["integrate", "update"])
def test_a_failed_rebase_keeps_an_edit_that_git_status_does_not_show(
    repository: Path, direction: str
) -> None:
    add_task_that_conflicts_at_one_commit(repository)
    fixture_repository.git(repository, "checkout", "--quiet", DRAFT_TASK)
    fixture_repository.git(repository, "update-index", "--assume-unchanged", "history.txt")
    (repository / "history.txt").write_text("a local edit that git status hides\n")
    before = head_of(repository, DRAFT_TASK)
    precheck(repository, DRAFT_TASK, direction)

    completed = integrate(repository, DRAFT_TASK, direction)

    assert completed.returncode == 1
    assert "could not be restored" not in completed.stderr
    assert (repository / "history.txt").read_text() == "a local edit that git status hides\n"
    assert checked_out(repository) == DRAFT_TASK
    assert head_of(repository, DRAFT_TASK) == before
    assert not (repository / ".git" / "rebase-merge").exists()
    assert not (repository / "milestone.txt").exists()


def change_during_the_rebase(repository: Path, command: str) -> None:
    """Run *command* while the rebase merges `milestone.txt`, and let that merge fail."""
    fixture_repository.git(repository, "config", "merge.meanwhile.driver", f"{command}; exit 1")
    (repository / ".git" / "info" / "attributes").write_text("milestone.txt merge=meanwhile\n")


@pytest.mark.parametrize("direction", ["integrate", "update"])
@pytest.mark.parametrize("in_a_worktree", [False, True])
def test_a_failed_rebase_keeps_an_edit_made_while_it_ran(
    repository: Path, direction: str, in_a_worktree: bool
) -> None:
    add_task_that_conflicts_at_one_commit(repository)
    directory = repository
    if in_a_worktree:
        directory = add_worktree(repository, DRAFT_TASK)
    else:
        fixture_repository.git(repository, "checkout", "--quiet", DRAFT_TASK)
    change_during_the_rebase(repository, "echo saved-while-rebasing >> history.txt")

    completed = integrate(repository, DRAFT_TASK, direction)

    assert completed.returncode == 1
    assert (directory / "history.txt").read_text().endswith("saved-while-rebasing\n")
    assert not (git_directory_of(directory) / "rebase-merge").exists()
    assert checked_out(directory) == DRAFT_TASK


def environment_with_git_wrapper(directory: Path, command: str, body: str) -> dict[str, str]:
    """Return an environment whose `git` runs *body* for the command that holds *command*.

    The nodes call `git -C <working tree> ...`, so `$2` in *body* is that tree,
    and `$git` is the real git.
    """
    shim = directory / "git"
    shim.write_text(
        "#!/bin/sh\n"
        f'git="{shutil.which("git")}"\n'
        f'case "$*" in *"{command}"*)\n{body}\n;;\nesac\n'
        'exec "$git" "$@"\n'
    )
    shim.chmod(0o755)
    return {**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}


def environment_where_git_refuses(directory: Path, refused: str) -> dict[str, str]:
    """Return an environment whose `git` fails on the command that holds *refused*."""
    return environment_with_git_wrapper(
        directory, refused, 'echo "refused for the test" >&2\nexit 1'
    )


def integrate_in(
    workspace: Path, branch: str, direction: str, environment: dict[str, str]
) -> subprocess.CompletedProcess:
    """Run the integrate node with *environment* in place of the test's own."""
    return run_node(
        node("apply-integration", "apply-integration.py"),
        workspace,
        {"gate": "autonomous", **derived_inputs(branch, direction)},
        environment,
    )


@pytest.mark.parametrize("refused", ["reset --merge", "rebase --quit"])
def test_a_rebase_that_cannot_be_taken_back_is_left_and_reported(
    repository: Path, tmp_path: Path, refused: str
) -> None:
    add_task_that_conflicts_at_one_commit(repository)

    completed = run_node(
        node("apply-integration", "apply-integration.py"),
        repository,
        {"gate": "autonomous", **derived_inputs(DRAFT_TASK, "update")},
        environment_where_git_refuses(tmp_path, refused),
    )

    assert completed.returncode == 1
    assert (
        f"the run's unfinished rebase is still there in {repository} (branch '{DRAFT_TASK}')"
        in completed.stderr
    ), completed.stderr
    assert "refused for the test" in completed.stderr
    assert f"git -C {repository} rebase --abort" in completed.stderr
    assert (repository / ".git" / "rebase-merge").exists()


def test_a_branch_that_cannot_be_checked_out_after_a_failed_rebase_is_reported(
    repository: Path,
) -> None:
    """The edited file differs on the branch, so git will not switch back to it."""
    add_task_that_conflicts_at_one_commit(repository)
    change_during_the_rebase(repository, "echo saved-while-rebasing >> gadget.txt")

    completed = integrate(repository, DRAFT_TASK, "update")

    assert completed.returncode == 1
    assert f"could not be switched back to '{DRAFT_TASK}'" in completed.stderr, completed.stderr
    assert f"git -C {repository} checkout -f {DRAFT_TASK}" in completed.stderr
    assert "saved-while-rebasing" in (repository / "gadget.txt").read_text()


# An edit that is staged while the commit hook works, before the hook refuses the commit.
STAGE_AND_REFUSE = 'echo "staged while the hook ran" >> history.txt\ngit add history.txt\nexit 1'


@pytest.mark.parametrize(
    "strategy, hook", [("squash", "pre-commit"), ("merge", "pre-merge-commit")]
)
def test_a_failed_write_keeps_an_edit_that_was_staged_meanwhile(
    repository: Path, strategy: str, hook: str
) -> None:
    set_task_strategy(repository, strategy)
    write_hook(repository, hook, STAGE_AND_REFUSE)
    before = head_of(repository, MILESTONE)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1
    assert (
        f"the run's unfinished merge is still there in {repository} (branch '{MILESTONE}') "
        "because what is staged there is no longer what the run put there" in completed.stderr
    ), completed.stderr
    assert git_output(repository, "show", ":history.txt").endswith("staged while the hook ran")
    assert (repository / "history.txt").read_text().endswith("staged while the hook ran\n")
    assert checked_out(repository) == MILESTONE
    assert head_of(repository, MILESTONE) == before


def test_a_broken_working_tree_the_run_does_not_write_in_is_no_obstacle(
    repository: Path, tmp_path: Path
) -> None:
    """A linked worktree whose `.git` file is gone cannot be asked for anything."""
    broken = tmp_path / "elsewhere"
    fixture_repository.git(repository, "worktree", "add", "--quiet", str(broken), "develop")
    (broken / ".git").unlink()

    assert precheck(repository, CLEAN_TASK, "integrate")["plan"]
    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("branch, returncode", [(CLEAN_TASK, 0), (CONFLICTING_TASK, 1)])
def test_a_tag_named_like_the_starting_branch_does_not_detach_the_checkout(
    repository: Path, branch: str, returncode: int
) -> None:
    fixture_repository.git(repository, "tag", "master", "develop")

    completed = integrate(repository, branch, "integrate")

    assert completed.returncode == returncode, completed.stderr
    assert "could not be restored" not in completed.stderr
    assert git_output(repository, "symbolic-ref", "HEAD") == "refs/heads/master"


STAGED_DURING_A_REBASE = "staged while the rebase ran"
NOT_THE_REBASE_ALONE = "because what is staged there is not only what the rebase put there"


def assert_rebase_left_with_the_staged_edit(
    completed: subprocess.CompletedProcess, directory: Path
) -> None:
    assert completed.returncode == 1
    assert NOT_THE_REBASE_ALONE in completed.stderr, completed.stderr
    assert f"git -C {directory} rebase --abort" in completed.stderr
    assert (directory / "history.txt").read_text().endswith(f"{STAGED_DURING_A_REBASE}\n")
    assert git_output(directory, "show", ":history.txt").endswith(STAGED_DURING_A_REBASE)
    assert (git_directory_of(directory) / "rebase-merge").exists()


@pytest.mark.parametrize("direction", ["integrate", "update"])
@pytest.mark.parametrize("in_a_worktree", [False, True])
def test_an_edit_staged_before_the_rebase_starts_is_kept(
    repository: Path, direction: str, in_a_worktree: bool
) -> None:
    """git stops on the changed index without a conflict, and nothing was being applied."""
    set_task_strategy(repository, "rebase")
    directory = add_worktree(repository, CLEAN_TASK) if in_a_worktree else repository
    write_hook(
        repository,
        "pre-rebase",
        f'echo "{STAGED_DURING_A_REBASE}" >> history.txt\ngit add history.txt',
    )

    completed = integrate(repository, CLEAN_TASK, direction)

    assert_rebase_left_with_the_staged_edit(completed, directory)


@pytest.mark.parametrize("direction", ["integrate", "update"])
def test_an_edit_staged_while_the_rebase_is_stopped_is_kept(
    repository: Path, tmp_path: Path, direction: str
) -> None:
    add_task_that_conflicts_at_one_commit(repository)
    environment = environment_with_git_wrapper(
        tmp_path,
        f"rebase {MILESTONE}",
        '"$git" "$@"\nstatus=$?\ncd "$2"\n'
        f'echo "{STAGED_DURING_A_REBASE}" >> history.txt\n'
        '"$git" add history.txt\nexit $status',
    )

    completed = integrate_in(repository, DRAFT_TASK, direction, environment)

    assert_rebase_left_with_the_staged_edit(completed, repository)


@pytest.mark.parametrize("direction", ["integrate", "update"])
def test_a_plain_rebase_conflict_is_taken_back(repository: Path, direction: str) -> None:
    """What the rebase itself staged for the commit it stopped at is not in the way."""
    add_task_that_conflicts_at_one_commit(repository)
    before = head_of(repository, DRAFT_TASK)

    completed = integrate(repository, DRAFT_TASK, direction)

    assert completed.returncode == 1
    assert "could not be restored" not in completed.stderr, completed.stderr
    assert not (repository / ".git" / "rebase-merge").exists()
    assert checked_out(repository) == "master"
    assert head_of(repository, DRAFT_TASK) == before
    assert git_output(repository, "status", "--porcelain", "--untracked-files=no") == ""


@pytest.mark.parametrize("in_a_worktree", [False, True])
def test_a_commit_added_to_the_rebased_source_stays_on_it(
    repository: Path, tmp_path: Path, in_a_worktree: bool
) -> None:
    """Both a commit on the source and a moved target fall between the rebase and the landing."""
    set_task_strategy(repository, "rebase")
    before = head_of(repository, CLEAN_TASK)
    if in_a_worktree:
        worktree = add_worktree(repository, CLEAN_TASK)
        commit_on_source = f'"$git" -C "{worktree}" commit --quiet --allow-empty -m "Added late"'
    else:
        commit_on_source = (
            f'added=$("$git" commit-tree "{CLEAN_TASK}^{{tree}}" -p {CLEAN_TASK} -m "Added late")\n'
            f'"$git" update-ref refs/heads/{CLEAN_TASK} "$added"'
        )
    environment = environment_with_git_wrapper(
        tmp_path,
        "merge --ff-only",
        f"{commit_on_source}\n"
        f'moved=$("$git" commit-tree "{MILESTONE}^{{tree}}" -p {MILESTONE} -m "concurrent move")\n'
        f'"$git" update-ref refs/heads/{MILESTONE} "$moved"',
    )

    completed = integrate_in(repository, CLEAN_TASK, "integrate", environment)

    assert completed.returncode == 1
    assert git_output(repository, "log", "-1", "--format=%s", CLEAN_TASK) == "Added late"
    added = head_of(repository, CLEAN_TASK)
    assert (
        f"branch '{CLEAN_TASK}' got new commits after the run rebased it, so it is left at "
        f"{added}; before the run it was at {before}" in completed.stderr
    ), completed.stderr


@pytest.mark.parametrize(
    "strategy, users_operation, record",
    [
        ("squash", "merge --quiet --strategy=ours --no-commit release/1.5", "MERGE_HEAD"),
        ("merge", "merge --quiet --strategy=ours --no-commit release/1.5", "MERGE_HEAD"),
        ("rebase", "rebase --quiet --exec false release/1.5", "rebase-merge"),
    ],
)
def test_an_operation_started_during_the_runs_checkout_is_left_alone(
    repository: Path, tmp_path: Path, strategy: str, users_operation: str, record: str
) -> None:
    set_task_strategy(repository, strategy)
    before = head_of(repository, MILESTONE)
    environment = environment_with_git_wrapper(
        tmp_path,
        f"checkout {MILESTONE}",
        f'"$git" "$@" || exit 1\n"$git" -C "$2" {users_operation}\nexit 0',
    )

    completed = integrate_in(repository, CLEAN_TASK, "integrate", environment)

    assert completed.returncode == 1
    operation = users_operation.split()[0]
    assert (
        f"a {operation} was started in {repository} while the run was writing" in completed.stderr
    ), completed.stderr
    assert (repository / ".git" / record).exists()
    if operation == "merge":
        assert checked_out(repository) == MILESTONE
        assert head_of(repository, MILESTONE) == before


USERS_MERGE = "merge --quiet --strategy=ours --no-commit release/1.5"

# The git command that finishes the write of each strategy and direction, and
# the branch the workspace is on when it has run.
LAST_WRITE_COMMANDS = [
    ("squash", "integrate", "commit --message", MILESTONE),
    ("merge", "integrate", "merge --no-ff", MILESTONE),
    ("rebase", "integrate", "merge --ff-only", MILESTONE),
    ("merge", "update", "merge --no-ff", CLEAN_TASK),
    ("rebase", "update", f"rebase {MILESTONE}", CLEAN_TASK),
]


@pytest.mark.parametrize("strategy, direction, last_write, written", LAST_WRITE_COMMANDS)
def test_a_merge_started_after_a_successful_write_is_left_open_and_reported(
    repository: Path, tmp_path: Path, strategy: str, direction: str, last_write: str, written: str
) -> None:
    set_task_strategy(repository, strategy)
    before = head_of(repository, written)
    environment = environment_with_git_wrapper(
        tmp_path, last_write, f'"$git" "$@" || exit 1\n"$git" -C "$2" {USERS_MERGE}\nexit 0'
    )

    completed = integrate_in(repository, CLEAN_TASK, direction, environment)

    assert completed.returncode == 0, completed.stderr
    assert head_of(repository, written) != before
    assert f"integrate: {written} is now at " in completed.stdout
    assert (repository / ".git" / "MERGE_HEAD").exists()
    assert checked_out(repository) == written
    said = " ".join(completed.stdout.split())
    assert (
        f"the write is done, but the checkout in {repository} is left on '{written}' and was "
        "not put back on 'master', because a merge was started there while the run was writing"
    ) in said
    assert f"Finish or abort it, then run 'git -C {repository} checkout master'" in said


@pytest.mark.parametrize("strategy, direction, last_write, written", LAST_WRITE_COMMANDS)
def test_a_switch_back_that_git_refuses_is_reported_after_a_successful_write(
    repository: Path, tmp_path: Path, strategy: str, direction: str, last_write: str, written: str
) -> None:
    set_task_strategy(repository, strategy)
    before = head_of(repository, written)
    # `history.txt` differs between `master` and the branch that is written, so
    # git refuses to switch back over an edit to it.
    environment = environment_with_git_wrapper(
        tmp_path,
        last_write,
        '"$git" "$@" || exit 1\necho "edited meanwhile" >> "$2/history.txt"\nexit 0',
    )
    headline = tmp_path / "headline.txt"
    environment["ARTALIZED_HEADLINE_FILE"] = str(headline)

    completed = integrate_in(repository, CLEAN_TASK, direction, environment)

    assert completed.returncode == 0, completed.stderr
    assert head_of(repository, written) != before
    assert checked_out(repository) == written
    assert (repository / "history.txt").read_text().endswith("edited meanwhile\n")
    said = " ".join(completed.stdout.split())
    assert (
        f"the write is done, but the checkout in {repository} is left on '{written}' and was "
        "not put back on 'master', because git would not switch back ("
    ) in said
    assert f"Clear what is in the way, then run 'git -C {repository} checkout master'" in said
    shown = headline.read_text()
    assert shown.startswith("integrate: the write is done, but the checkout in ")
    assert shown.endswith("checkout master'\n")


def test_a_write_on_the_branch_the_user_is_on_says_nothing_about_the_checkout(
    repository: Path, tmp_path: Path
) -> None:
    fixture_repository.git(repository, "checkout", "--quiet", MILESTONE)
    headline = tmp_path / "headline.txt"
    environment = {**os.environ, "ARTALIZED_HEADLINE_FILE": str(headline)}

    completed = integrate_in(repository, CLEAN_TASK, "integrate", environment)

    assert completed.returncode == 0, completed.stderr
    assert checked_out(repository) == MILESTONE
    assert "the write is done, but" not in completed.stdout
    assert not headline.exists()


IN_THE_WAY = "local.cfg"
MINE = "my own settings\n"


def track_on(repository: Path, branch: str, name: str = IN_THE_WAY) -> None:
    """Commit a file *name* on *branch*, and leave the workspace on `master`."""
    fixture_repository.git(repository, "checkout", "--quiet", branch)
    (repository / name).parent.mkdir(parents=True, exist_ok=True)
    (repository / name).write_text("tracked\n")
    fixture_repository.git(repository, "add", "--force", name)
    fixture_repository.git(repository, "commit", "--quiet", "--message", f"Track {name}")
    fixture_repository.git(repository, "checkout", "--quiet", "master")


def ignore(repository: Path, pattern: str) -> None:
    """Ignore *pattern* in every working tree of *repository*, without a commit."""
    with (repository / ".git" / "info" / "exclude").open("a", encoding="utf-8") as handle:
        handle.write(f"{pattern}\n")


def state_of(repository: Path) -> tuple[str, str, str]:
    """Return where the workspace is, and where the two branches of the clean task are."""
    return (
        position_of(repository),
        head_of(repository, f"refs/heads/{CLEAN_TASK}"),
        head_of(repository, f"refs/heads/{MILESTONE}"),
    )


def assert_refused_for_files_in_the_way(message: str, directory: Path, *names: str) -> None:
    said = " ".join(message.split())
    assert (
        f"{directory} holds files that git does not track there, and the run would overwrite or "
        "delete them"
    ) in said
    assert f"because the run writes a file in the same place: {', '.join(names)}. Move them out" in said
    assert said.endswith("then run again. Nothing was changed")


@pytest.mark.parametrize("direction", ["integrate", "update"])
@pytest.mark.parametrize("tracked_on", [CLEAN_TASK, MILESTONE])
def test_precheck_refuses_an_ignored_file_that_a_branch_of_the_run_tracks(
    repository: Path, direction: str, tracked_on: str
) -> None:
    track_on(repository, tracked_on)
    ignore(repository, IN_THE_WAY)
    (repository / IN_THE_WAY).write_text(MINE)
    before = state_of(repository)

    message = refused_precheck(repository, CLEAN_TASK, direction)

    assert_refused_for_files_in_the_way(message, repository, IN_THE_WAY)
    assert (repository / IN_THE_WAY).read_text() == MINE
    assert state_of(repository) == before


@pytest.mark.parametrize("strategy", ["squash", "merge", "rebase"])
@pytest.mark.parametrize("direction", ["integrate", "update"])
@pytest.mark.parametrize("starting_on", ["master", "the branch that is written"])
def test_integrate_keeps_an_ignored_file_that_a_branch_of_the_run_tracks(
    repository: Path, strategy: str, direction: str, starting_on: str
) -> None:
    set_task_strategy(repository, strategy)
    source, target = (
        (CLEAN_TASK, MILESTONE) if direction == "integrate" else (MILESTONE, CLEAN_TASK)
    )
    track_on(repository, source)
    ignore(repository, IN_THE_WAY)
    if starting_on != "master":
        fixture_repository.git(repository, "checkout", "--quiet", target)
    (repository / IN_THE_WAY).write_text(MINE)
    before = state_of(repository)

    completed = integrate(repository, CLEAN_TASK, direction)

    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, repository, IN_THE_WAY)
    assert (repository / IN_THE_WAY).read_text() == MINE
    assert state_of(repository) == before


def test_an_ignored_file_in_the_worktree_that_is_written_stops_the_run(repository: Path) -> None:
    track_on(repository, CLEAN_TASK)
    ignore(repository, IN_THE_WAY)
    worktree = add_worktree(repository, MILESTONE)
    (worktree / IN_THE_WAY).write_text(MINE)
    before = state_of(repository)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, worktree, IN_THE_WAY)
    assert (worktree / IN_THE_WAY).read_text() == MINE
    assert state_of(repository) == before


def test_an_ignored_file_that_only_a_replayed_commit_has_stops_a_rebase(repository: Path) -> None:
    set_task_strategy(repository, "rebase")
    track_on(repository, CLEAN_TASK)
    fixture_repository.git(repository, "checkout", "--quiet", CLEAN_TASK)
    fixture_repository.git(repository, "rm", "--quiet", IN_THE_WAY)
    fixture_repository.git(repository, "commit", "--quiet", "--message", f"Remove {IN_THE_WAY}")
    fixture_repository.git(repository, "checkout", "--quiet", "master")
    ignore(repository, IN_THE_WAY)
    (repository / IN_THE_WAY).write_text(MINE)
    before = state_of(repository)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, repository, IN_THE_WAY)
    assert (repository / IN_THE_WAY).read_text() == MINE
    assert state_of(repository) == before


@pytest.mark.parametrize(
    "tracked, mine, named",
    [
        ("cache/index.txt", "cache", "cache"),
        ("cache", "cache/mine.bin", "cache/mine.bin"),
    ],
)
def test_an_ignored_file_where_a_folder_has_to_be_stops_the_run_and_the_reverse(
    repository: Path, tracked: str, mine: str, named: str
) -> None:
    track_on(repository, CLEAN_TASK, tracked)
    ignore(repository, "cache")
    (repository / mine).parent.mkdir(parents=True, exist_ok=True)
    (repository / mine).write_text(MINE)
    before = state_of(repository)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, repository, named)
    assert (repository / mine).read_text() == MINE
    assert state_of(repository) == before


def test_precheck_names_an_untracked_file_that_is_in_the_way(repository: Path) -> None:
    track_on(repository, CLEAN_TASK)
    (repository / IN_THE_WAY).write_text(MINE)

    message = refused_precheck(repository, CLEAN_TASK, "integrate")

    assert_refused_for_files_in_the_way(message, repository, IN_THE_WAY)
    assert (repository / IN_THE_WAY).read_text() == MINE


def test_more_files_in_the_way_than_are_named_are_counted(repository: Path) -> None:
    names = [f"settings/{number}.cfg" for number in range(7)]
    for name in names:
        track_on(repository, CLEAN_TASK, name)
    ignore(repository, "settings")
    for name in names:
        (repository / name).parent.mkdir(exist_ok=True)
        (repository / name).write_text(MINE)

    message = refused_precheck(repository, CLEAN_TASK, "integrate")

    said = " ".join(message.split())
    assert f"because the run writes a file in the same place: {', '.join(names[:5])} and 2 more. Move them out" in said


@pytest.mark.parametrize("strategy", ["squash", "rebase"])
def test_ignored_files_that_no_branch_of_the_run_tracks_are_no_obstacle(
    repository: Path, strategy: str
) -> None:
    set_task_strategy(repository, strategy)
    track_on(repository, CLEAN_TASK, "build/notes.txt")
    ignore(repository, "*.o")
    ignore(repository, "node_modules")
    kept = [repository / "build" / "widget.o", repository / "node_modules" / "package" / "index.js"]
    for path in kept:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(MINE)
    precheck(repository, CLEAN_TASK, "integrate")

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 0, completed.stderr
    assert [path.read_text() for path in kept] == [MINE, MINE]
    assert "notes.txt" in git_output(repository, "ls-tree", "-r", "--name-only", MILESTONE)
    assert checked_out(repository) == "master"


def add_tag_on_an_older_commit(repository: Path, name: str) -> None:
    """Give a tag the name of a branch, at a commit that the branch left behind."""
    fixture_repository.git(repository, "tag", name, "develop")


@pytest.mark.parametrize("strategy", ["squash", "merge", "rebase"])
def test_a_tag_named_like_the_task_branch_does_not_hide_it_from_a_land(
    repository: Path, strategy: str
) -> None:
    set_task_strategy(repository, strategy)
    add_tag_on_an_older_commit(repository, CLEAN_TASK)

    plan = json.loads(precheck(repository, CLEAN_TASK, "integrate")["plan"])
    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert (plan["source"], plan["target"]) == (CLEAN_TASK, MILESTONE)
    assert completed.returncode == 0, completed.stderr
    landed = git_output(repository, "show", f"refs/heads/{MILESTONE}:widget.txt")
    assert landed == "Widget scaffold\nWidget states"
    assert git_output(repository, "symbolic-ref", "HEAD") == "refs/heads/master"


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
@pytest.mark.parametrize("tagged", [CLEAN_TASK, MILESTONE])
def test_a_tag_named_like_a_branch_does_not_change_what_an_update_brings(
    repository: Path, strategy: str, tagged: str
) -> None:
    set_task_strategy(repository, strategy)
    add_tag_on_an_older_commit(repository, tagged)

    completed = integrate(repository, CLEAN_TASK, "update")

    assert completed.returncode == 0, completed.stderr
    task = f"refs/heads/{CLEAN_TASK}"
    assert git_output(repository, "show", f"{task}:milestone.txt") == "Milestone notes"
    assert git_output(repository, "show", f"{task}:widget.txt") == "Widget scaffold\nWidget states"
    assert git_output(repository, "rev-list", "--count", f"{task}..refs/heads/{MILESTONE}") == "0"


@pytest.mark.parametrize("strategy", ["squash", "merge", "rebase"])
def test_a_tag_named_like_the_parent_does_not_change_where_a_branch_lands(
    repository: Path, strategy: str
) -> None:
    set_task_strategy(repository, strategy)
    add_tag_on_an_older_commit(repository, MILESTONE)
    develop = head_of(repository, "refs/heads/develop")
    milestone = head_of(repository, f"refs/heads/{MILESTONE}")

    plan = json.loads(precheck(repository, CLEAN_TASK, "integrate")["plan"])
    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert plan["target"] == MILESTONE
    assert completed.returncode == 0, completed.stderr
    assert head_of(repository, "refs/heads/develop") == develop
    assert head_of(repository, f"refs/heads/{MILESTONE}") != milestone
    landed = git_output(repository, "show", f"refs/heads/{MILESTONE}:widget.txt")
    assert landed == "Widget scaffold\nWidget states"
    assert f"integrate: {MILESTONE} is now at " in completed.stdout
    reported = completed.stdout.strip().rsplit(" ", 1)[1]
    assert head_of(repository, f"refs/heads/{MILESTONE}").startswith(reported)


def test_a_conflict_is_found_between_the_branches_and_not_a_tag(repository: Path) -> None:
    add_tag_on_an_older_commit(repository, CONFLICTING_TASK)

    message = refused_precheck(repository, CONFLICTING_TASK, "integrate")

    assert f"{CONFLICTING_TASK} and {MILESTONE} conflict in history.txt" in message


def test_the_review_gets_the_branch_and_not_a_tag_with_its_name(repository: Path) -> None:
    add_tag_on_an_older_commit(repository, CLEAN_TASK)

    text = described_change(repository, CLEAN_TASK, "integrate")

    assert f"Commits that {MILESTONE} receives (2)" in text
    assert "+Widget states" in text


def test_a_merge_commit_names_the_branch_as_before(repository: Path) -> None:
    set_task_strategy(repository, "merge")

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 0, completed.stderr
    subject = git_output(repository, "log", "-1", "--format=%s", MILESTONE)
    assert subject == f"Merge branch '{CLEAN_TASK}' into {MILESTONE}"


def test_push_publishes_the_branch_and_not_a_tag_with_its_name(
    repository: Path, tmp_path: Path
) -> None:
    remote = tmp_path / "remote.git"
    publishing_repository(repository, remote)
    add_tag_on_an_older_commit(repository, MILESTONE)

    completed = run_node(
        node("push", "push.py"), repository, derived_inputs(CLEAN_TASK, "integrate")
    )

    assert completed.returncode == 0, completed.stderr
    assert f"push: {MILESTONE} published to origin" in completed.stdout
    published = git_output(remote, "rev-parse", f"refs/heads/{MILESTONE}")
    assert published == head_of(repository, f"refs/heads/{MILESTONE}")


@pytest.mark.parametrize("direction", ["integrate", "update"])
def test_the_name_git_gives_a_branch_beside_a_tag_means_the_branch(
    repository: Path, direction: str
) -> None:
    add_tag_on_an_older_commit(repository, CLEAN_TASK)

    plan = json.loads(precheck(repository, f"heads/{CLEAN_TASK}", direction)["plan"])
    completed = integrate(repository, f"heads/{CLEAN_TASK}", direction)

    assert (plan["branch"], plan["branchId"]) == (CLEAN_TASK, CLEAN_TASK)
    assert {plan["source"], plan["target"]} == {CLEAN_TASK, MILESTONE}
    assert completed.returncode == 0, completed.stderr


def test_a_branch_whose_name_starts_with_heads_is_not_taken_for_another(repository: Path) -> None:
    fixture_repository.git(repository, "branch", f"heads/{CLEAN_TASK}", CLEAN_TASK)

    plan = json.loads(precheck(repository, f"heads/{CLEAN_TASK}", "update")["plan"])

    assert plan["branch"] == f"heads/{CLEAN_TASK}"


@pytest.mark.parametrize("direction", ["integrate", "update"])
def test_a_file_outside_the_folder_the_run_starts_in_is_seen(
    repository: Path, direction: str
) -> None:
    track_on(repository, CLEAN_TASK if direction == "integrate" else MILESTONE, "root.cfg")
    ignore(repository, "root.cfg")
    (repository / "root.cfg").write_text(MINE)
    project = repository / "app"
    project.mkdir()
    before = state_of(repository)

    message = refused_precheck(project, CLEAN_TASK, direction)
    completed = integrate(project, CLEAN_TASK, direction)

    assert_refused_for_files_in_the_way(message, repository, "root.cfg")
    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, repository, "root.cfg")
    assert (repository / "root.cfg").read_text() == MINE
    assert state_of(repository) == before


def test_a_file_inside_a_nested_repository_is_in_the_way(repository: Path) -> None:
    track_on(repository, CLEAN_TASK, "vendor/lib/x.txt")
    ignore(repository, "vendor")
    clone = repository / "vendor" / "lib"
    clone.mkdir(parents=True)
    fixture_repository.git(clone, "init", "--quiet")
    (clone / "x.txt").write_text(MINE)
    before = state_of(repository)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, repository, "vendor/lib/x.txt")
    assert (clone / "x.txt").read_text() == MINE
    assert state_of(repository) == before


def test_a_tracked_file_under_a_second_spelling_is_not_in_the_way(repository: Path) -> None:
    # A file system that does not tell upper case from lower case answers for
    # both spellings with one file; a hard link does the same here.
    track_on(repository, CLEAN_TASK, "History.txt")
    os.link(repository / "history.txt", repository / "History.txt")

    precheck(repository, CLEAN_TASK, "integrate")


def add_submodule_entry(repository: Path, branch: str, name: str) -> None:
    """Commit a submodule entry *name* on *branch*, and leave the workspace on `master`."""
    fixture_repository.git(repository, "checkout", "--quiet", branch)
    commit = head_of(repository, "HEAD")
    fixture_repository.git(repository, "update-index", "--add", "--cacheinfo", f"160000,{commit},{name}")
    fixture_repository.git(repository, "commit", "--quiet", "--message", f"Add {name}")
    fixture_repository.git(repository, "checkout", "--quiet", "master")


@pytest.mark.parametrize("strategy", ["squash", "rebase"])
def test_a_folder_left_by_a_submodule_does_not_stop_a_run(
    repository: Path, strategy: str
) -> None:
    set_task_strategy(repository, strategy)
    add_submodule_entry(repository, CLEAN_TASK, "sub")
    # Git leaves the folder of a submodule behind when it switches away.
    (repository / "sub").mkdir(exist_ok=True)
    (repository / "sub" / "edited.txt").write_text(MINE)
    precheck(repository, CLEAN_TASK, "integrate")

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 0, completed.stderr
    assert (repository / "sub" / "edited.txt").read_text() == MINE


def test_an_ignored_file_at_the_path_of_a_submodule_stops_the_run(repository: Path) -> None:
    add_submodule_entry(repository, CLEAN_TASK, "sub")
    shutil.rmtree(repository / "sub", ignore_errors=True)
    ignore(repository, "sub")
    (repository / "sub").write_text(MINE)

    message = refused_precheck(repository, CLEAN_TASK, "integrate")

    assert_refused_for_files_in_the_way(message, repository, "sub")


@pytest.mark.parametrize("annotation", [(), ("--annotate", "--message", "TAGMSG")])
@pytest.mark.parametrize(
    "direction, merged, written",
    [("integrate", CLEAN_TASK, MILESTONE), ("update", MILESTONE, CLEAN_TASK)],
)
def test_a_tag_at_the_tip_of_a_branch_is_not_merged_in_its_place(
    repository: Path, annotation: tuple[str, ...], direction: str, merged: str, written: str
) -> None:
    set_task_strategy(repository, "merge")
    fixture_repository.git(repository, "tag", *annotation, merged, f"refs/heads/{merged}")

    completed = integrate(repository, CLEAN_TASK, direction)

    assert completed.returncode == 0, completed.stderr
    message = git_output(repository, "log", "-1", "--format=%B", f"refs/heads/{written}")
    assert message == f"Merge branch 'refs/heads/{merged}' into {written}"
    assert "TAGMSG" not in message


def stop_tracking_on_the_milestone(repository: Path, name: str) -> None:
    """Keep *name* on the task, and remove it from the milestone's index only."""
    track_on(repository, MILESTONE, name)
    fixture_repository.git(repository, "checkout", "--quiet", CLEAN_TASK)
    fixture_repository.git(repository, "merge", "--quiet", "--no-edit", MILESTONE)
    fixture_repository.git(repository, "checkout", "--quiet", MILESTONE)
    fixture_repository.git(repository, "rm", "--quiet", "--cached", name)
    fixture_repository.git(repository, "commit", "--quiet", "--message", f"Stop tracking {name}")
    (repository / name).unlink()
    fixture_repository.git(repository, "checkout", "--quiet", "master")
    ignore(repository, name)


@pytest.mark.parametrize("strategy", ["squash", "merge"])
@pytest.mark.parametrize("starting_on", ["master", MILESTONE])
def test_a_file_that_the_parent_stopped_tracking_is_left_alone(
    repository: Path, strategy: str, starting_on: str
) -> None:
    set_task_strategy(repository, strategy)
    stop_tracking_on_the_milestone(repository, ".env")
    fixture_repository.git(repository, "checkout", "--quiet", starting_on)
    (repository / ".env").write_text(MINE)
    precheck(repository, CLEAN_TASK, "integrate")

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 0, completed.stderr
    assert (repository / ".env").read_bytes() == MINE.encode()
    landed = git_output(repository, "show", f"{MILESTONE}:widget.txt")
    assert landed == "Widget scaffold\nWidget states"


def test_a_rebase_still_stops_for_a_file_that_the_parent_stopped_tracking(repository: Path) -> None:
    set_task_strategy(repository, "rebase")
    stop_tracking_on_the_milestone(repository, ".env")
    (repository / ".env").write_text(MINE)

    message = refused_precheck(repository, CLEAN_TASK, "integrate")

    assert_refused_for_files_in_the_way(message, repository, ".env")


@pytest.mark.parametrize("strategy", ["squash", "merge", "rebase"])
def test_a_file_where_a_renamed_folder_takes_a_new_file_stops_the_run(
    repository: Path, strategy: str
) -> None:
    set_task_strategy(repository, strategy)
    fixture_repository.git(repository, "config", "merge.directoryRenames", "true")
    track_on(repository, MILESTONE, "old/kept.txt")
    fixture_repository.git(repository, "checkout", "--quiet", CLEAN_TASK)
    fixture_repository.git(repository, "merge", "--quiet", "--no-edit", MILESTONE)
    fixture_repository.git(repository, "checkout", "--quiet", "master")
    track_on(repository, CLEAN_TASK, "old/new.cfg")
    fixture_repository.git(repository, "checkout", "--quiet", MILESTONE)
    fixture_repository.git(repository, "mv", "old", "new")
    fixture_repository.git(repository, "commit", "--quiet", "--message", "Rename the folder")
    fixture_repository.git(repository, "checkout", "--quiet", "master")
    ignore(repository, "new.cfg")
    (repository / "new").mkdir(exist_ok=True)
    (repository / "new" / "new.cfg").write_text(MINE)
    before = state_of(repository)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, repository, "new/new.cfg")
    assert (repository / "new" / "new.cfg").read_text() == MINE
    assert state_of(repository) == before


@pytest.mark.parametrize("name", [b"caf\xe9.cfg", b"caf\xe9/settings.cfg"])
def test_a_file_name_that_is_not_utf_8_is_seen(repository: Path, name: bytes) -> None:
    mine = os.fsdecode(name)
    track_on(repository, CLEAN_TASK, mine)
    ignore(repository, "*.cfg")
    (repository / mine).parent.mkdir(exist_ok=True)
    (repository / mine).write_text(MINE)
    before = state_of(repository)

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 1, completed.stdout
    assert "holds files that git does not track there" in completed.stderr
    assert (repository / mine).read_text() == MINE
    assert state_of(repository) == before


@pytest.mark.parametrize("direction", ["integrate", "update"])
@pytest.mark.parametrize("own_repository", [False, True], ids=["folder", "repository"])
def test_a_folder_inside_a_nested_repository_is_in_the_way(
    repository: Path, direction: str, own_repository: bool
) -> None:
    track_on(repository, CLEAN_TASK if direction == "integrate" else MILESTONE, "vendor/lib/d")
    ignore(repository, "vendor")
    clone = repository / "vendor" / "lib"
    folder = clone / "d"
    folder.mkdir(parents=True)
    fixture_repository.git(clone, "init", "--quiet")
    (folder / "own.txt").write_text(MINE)
    if own_repository:
        fixture_repository.git(folder, "init", "--quiet")
    named = "vendor/lib/d/" if own_repository else "vendor/lib/d/own.txt"
    before = state_of(repository)

    message = refused_precheck(repository, CLEAN_TASK, direction)
    completed = integrate(repository, CLEAN_TASK, direction)

    assert_refused_for_files_in_the_way(message, repository, named)
    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, repository, named)
    assert (folder / "own.txt").read_text() == MINE
    assert (folder / ".git").is_dir() == own_repository
    assert state_of(repository) == before


# A signing program that needs no key: it signs with a fixed text and, asked to
# check a signature, prints a line, as gpg does.
SIGNING_PROGRAM = """#!/bin/sh
case "$*" in
*--verify*)
    echo "gpg: Signature made by nobody" >&2
    ;;
*)
    cat > /dev/null
    echo "[GNUPG:] SIG_CREATED " >&2
    printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nnone\\n-----END PGP SIGNATURE-----\\n'
    ;;
esac
"""


def test_a_shown_signature_does_not_hide_a_file_of_a_replayed_commit(
    repository: Path, tmp_path: Path
) -> None:
    set_task_strategy(repository, "rebase")
    program = tmp_path / "sign.sh"
    program.write_text(SIGNING_PROGRAM)
    program.chmod(0o755)
    fixture_repository.git(repository, "config", "gpg.program", str(program))
    fixture_repository.git(repository, "config", "commit.gpgSign", "true")
    track_on(repository, CLEAN_TASK)
    fixture_repository.git(repository, "checkout", "--quiet", CLEAN_TASK)
    fixture_repository.git(repository, "rm", "--quiet", IN_THE_WAY)
    fixture_repository.git(repository, "commit", "--quiet", "--message", f"Remove {IN_THE_WAY}")
    fixture_repository.git(repository, "checkout", "--quiet", "master")
    fixture_repository.git(repository, "config", "commit.gpgSign", "false")
    fixture_repository.git(repository, "config", "log.showSignature", "true")
    ignore(repository, IN_THE_WAY)
    (repository / IN_THE_WAY).write_text(MINE)

    message = refused_precheck(repository, CLEAN_TASK, "integrate")

    assert_refused_for_files_in_the_way(message, repository, IN_THE_WAY)
    assert (repository / IN_THE_WAY).read_text() == MINE


SUBMODULE = "libs/sub"


def add_submodule(repository: Path, source: Path) -> Path:
    """Commit a submodule, cloned from *source*, on `master`, and return its folder."""
    fixture_repository.git(repository, "init", "--quiet", str(source))
    commit_in(source, "inside.txt")
    fixture_repository.git(
        repository, "-c", "protocol.file.allow=always",
        "submodule", "--quiet", "add", str(source), SUBMODULE,
    )
    fixture_repository.git(repository, "commit", "--quiet", "--message", f"Add {SUBMODULE}")
    return repository / SUBMODULE


def commit_in(directory: Path, name: str) -> None:
    """Commit a file *name* in the repository at *directory*, which may have no identity."""
    (directory / name).write_text("tracked\n")
    fixture_repository.git(directory, "add", name)
    fixture_repository.git(
        directory, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "--message", f"Add {name}",
    )


def refused_and_kept(repository: Path, direction: str, named: str) -> None:
    """Both steps name *named* and the branches and the checkout stay as they were."""
    before = state_of(repository)
    message = refused_precheck(repository, CLEAN_TASK, direction)
    completed = integrate(repository, CLEAN_TASK, direction)
    assert_refused_for_files_in_the_way(message, repository, named)
    assert completed.returncode == 1, completed.stdout
    assert_refused_for_files_in_the_way(completed.stderr, repository, named)
    assert state_of(repository) == before


@pytest.mark.parametrize("direction", ["integrate", "update"])
@pytest.mark.parametrize("ignored", [False, True], ids=["untracked", "ignored"])
@pytest.mark.parametrize("taken", [SUBMODULE, "libs"])
def test_an_own_file_in_a_submodule_that_a_file_replaces_is_in_the_way(
    repository: Path, tmp_path: Path, direction: str, ignored: bool, taken: str
) -> None:
    set_task_strategy(repository, "rebase")
    track_on(repository, CLEAN_TASK if direction == "integrate" else MILESTONE, taken)
    folder = add_submodule(repository, tmp_path / "source")
    if ignored:
        exclude = git_output(folder, "rev-parse", "--git-path", "info/exclude")
        with (folder / exclude).open("a", encoding="utf-8") as handle:
            handle.write("own.txt\n")
    (folder / "own.txt").write_text(MINE)

    refused_and_kept(repository, direction, f"{SUBMODULE}/own.txt")

    assert (folder / "own.txt").read_text() == MINE


def add_submodule_with_inner(repository: Path, tmp_path: Path) -> Path:
    """Commit a submodule that has a submodule `inner` itself, and return the folder of the inner one."""
    source, inner_source = tmp_path / "source", tmp_path / "inner-source"
    for directory in (source, inner_source):
        fixture_repository.git(repository, "init", "--quiet", str(directory))
    commit_in(inner_source, "inside.txt")
    fixture_repository.git(
        source, "-c", "protocol.file.allow=always",
        "submodule", "--quiet", "add", str(inner_source), "inner",
    )
    fixture_repository.git(
        source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "--message", "Add inner",
    )
    folder = add_submodule(repository, source)
    fixture_repository.git(
        repository, "-c", "protocol.file.allow=always",
        "submodule", "--quiet", "update", "--init", "--recursive",
    )
    return folder / "inner"


@pytest.mark.parametrize("direction", ["integrate", "update"])
@pytest.mark.parametrize("ignored", [False, True], ids=["untracked", "ignored"])
@pytest.mark.parametrize("taken", [SUBMODULE, "libs"])
def test_an_own_file_in_a_submodule_of_a_submodule_that_a_file_replaces_is_in_the_way(
    repository: Path, tmp_path: Path, direction: str, ignored: bool, taken: str
) -> None:
    set_task_strategy(repository, "rebase")
    track_on(repository, CLEAN_TASK if direction == "integrate" else MILESTONE, taken)
    inner = add_submodule_with_inner(repository, tmp_path)
    if ignored:
        exclude = git_output(inner, "rev-parse", "--git-path", "info/exclude")
        (inner / exclude).parent.mkdir(parents=True, exist_ok=True)
        with (inner / exclude).open("a", encoding="utf-8") as handle:
            handle.write("own.txt\n")
    (inner / "own.txt").write_text(MINE)

    refused_and_kept(repository, direction, f"{SUBMODULE}/inner/own.txt")

    assert (inner / "own.txt").read_text() == MINE


def test_a_repository_that_only_the_folder_of_an_inner_submodule_holds_is_in_the_way(
    repository: Path, tmp_path: Path
) -> None:
    set_task_strategy(repository, "rebase")
    track_on(repository, CLEAN_TASK, SUBMODULE)
    folder = add_submodule(repository, tmp_path / "source")
    own = folder / "own"
    own.mkdir()
    fixture_repository.git(own, "init", "--quiet")
    commit_in(own, "inside.txt")
    fixture_repository.git(folder, "add", "own")
    fixture_repository.git(
        folder, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "--message", "Add own",
    )
    fixture_repository.git(repository, "add", SUBMODULE)
    fixture_repository.git(repository, "commit", "--quiet", "--message", "Move the submodule on")

    refused_and_kept(repository, "integrate", f"{SUBMODULE}/own/")

    assert (own / ".git").is_dir()


def test_clean_submodules_inside_a_submodule_that_a_file_replaces_still_land(
    repository: Path, tmp_path: Path
) -> None:
    set_task_strategy(repository, "rebase")
    track_on(repository, CLEAN_TASK, SUBMODULE)
    add_submodule_with_inner(repository, tmp_path)
    precheck(repository, CLEAN_TASK, "integrate")

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 0, completed.stderr
    assert git_output(repository, "show", f"{MILESTONE}:{SUBMODULE}") == "tracked"


@pytest.mark.parametrize("direction", ["integrate", "update"])
def test_a_repository_that_only_a_submodule_folder_holds_is_in_the_way(
    repository: Path, direction: str
) -> None:
    set_task_strategy(repository, "rebase")
    track_on(repository, CLEAN_TASK if direction == "integrate" else MILESTONE, SUBMODULE)
    folder = repository / SUBMODULE
    folder.mkdir(parents=True)
    fixture_repository.git(folder, "init", "--quiet")
    commit_in(folder, "inside.txt")
    fixture_repository.git(repository, "add", SUBMODULE)
    fixture_repository.git(repository, "commit", "--quiet", "--message", f"Add {SUBMODULE}")

    refused_and_kept(repository, direction, f"{SUBMODULE}/")

    assert (folder / ".git").is_dir()


def test_a_submodule_that_was_never_filled_keeps_the_files_in_its_folder(
    repository: Path, tmp_path: Path
) -> None:
    set_task_strategy(repository, "rebase")
    track_on(repository, CLEAN_TASK, SUBMODULE)
    folder = add_submodule(repository, tmp_path / "source")
    fixture_repository.git(repository, "submodule", "--quiet", "deinit", "--force", SUBMODULE)
    (folder / "own.txt").write_text(MINE)

    refused_and_kept(repository, "integrate", f"{SUBMODULE}/own.txt")

    assert (folder / "own.txt").read_text() == MINE


def test_a_clean_submodule_that_a_file_replaces_still_lands(
    repository: Path, tmp_path: Path
) -> None:
    set_task_strategy(repository, "rebase")
    track_on(repository, CLEAN_TASK, SUBMODULE)
    add_submodule(repository, tmp_path / "source")
    precheck(repository, CLEAN_TASK, "integrate")

    completed = integrate(repository, CLEAN_TASK, "integrate")

    assert completed.returncode == 0, completed.stderr
    assert git_output(repository, "show", f"{MILESTONE}:{SUBMODULE}") == "tracked"


def test_a_folder_that_cannot_be_looked_into_is_named(repository: Path) -> None:
    track_on(repository, CLEAN_TASK, "closed/inside.txt")
    closed = repository / "closed"
    closed.mkdir()
    closed.chmod(0)
    try:
        if os.access(closed, os.X_OK):
            pytest.skip("this user may look into every folder")
        message = refused_precheck(repository, CLEAN_TASK, "integrate")
    finally:
        closed.chmod(0o755)

    said = " ".join(message.split())
    assert f"precheck: {closed} cannot be looked into (Permission denied)" in said
    assert said.endswith("then run again. Nothing was changed")
    assert "Traceback" not in message
