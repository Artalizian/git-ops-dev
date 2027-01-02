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

"""What the repository tells a newcomer is true: the install steps, how it is released and tested,
what each release changed and how to report a vulnerability."""

import json
import re
from pathlib import Path

import pytest

PACK_ROOT = Path(__file__).resolve().parents[1]
README = (PACK_ROOT / "README.md").read_text()
PACK_NAME = json.loads((PACK_ROOT / "manifest.json").read_text())["name"]
PACK_VERSION = json.loads((PACK_ROOT / "manifest.json").read_text())["version"]
REPOSITORY = json.loads((PACK_ROOT / "release" / "release.json").read_text())["repository"]


def _section(document: str, heading: str) -> str:
    """Return the text under the `## <heading>` line, up to the next `## ` heading."""
    pattern = rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)"
    match = re.search(pattern, document, re.MULTILINE | re.DOTALL)
    assert match, f"there is no section '## {heading}'"
    return match.group(1)


def _document(name: str) -> str:
    path = PACK_ROOT / name
    assert path.is_file(), f"{name} is missing"
    return path.read_text()


def _changelog_section(heading: str) -> str:
    """Return the CHANGELOG section whose heading starts with *heading*, on one line."""
    sections = _document("CHANGELOG.md").split("\n## ")[1:]
    (section,) = [text for text in sections if text.split()[0] == heading]
    return " ".join(section.split())


def test_install_adds_the_release_by_the_address_of_its_declaration():
    install = _section(README, "Install")
    declaration = (
        f"https://github.com/{REPOSITORY}/releases/download/v{PACK_VERSION}/"
        f"{PACK_NAME}-{PACK_VERSION}.declaration.json"
    )
    assert f"\nartalized pack add {declaration}\n" in install
    assert install.index("trusted-publishers.json") < install.index("artalized pack add https://")
    assert "signature of artalized verified" in install


@pytest.mark.parametrize("retired", ["install-packs", "dependencies.json"])
def test_install_has_no_step_done_by_hand(retired):
    assert retired not in _section(README, "Install")


def test_releasing_says_where_the_tests_and_a_release_run():
    releasing = " ".join(_section(README, "Releasing").split())
    assert "is not used" not in README
    assert "GitHub Actions runs the tests on every pull request" in releasing
    assert "`release/release.py` on the maintainer's machine" in releasing
    assert (PACK_ROOT / ".github" / "workflows" / "ci.yml").is_file()


def test_releasing_says_what_the_release_notes_carry_and_when_nothing_is_published():
    releasing = " ".join(_section(README, "Releasing").split())
    assert "turn the `## Unreleased` heading of [CHANGELOG.md](CHANGELOG.md) into" in releasing
    assert "the [Install](#install) section as it is written here" in releasing
    assert "while it still lists changes under `## Unreleased`" in releasing


def test_releasing_says_what_the_version_list_is_and_where_the_newest_one_is():
    releasing = " ".join(_section(README, "Releasing").split())
    list_name = f"{PACK_NAME}.versions.json"
    assert f"`{list_name}`" in releasing
    assert f"https://github.com/{REPOSITORY}/releases/latest/download/{list_name}" in releasing
    assert "--version-list-only" in releasing
    assert "or when replacing the list failed" in releasing
    assert "`MAJOR[.MINOR[.PATCH]]` without a suffix" in releasing
    assert "is not listed" in releasing
    assert "or while an earlier release cannot be read" in releasing
    assert "versions.json" not in _section(README, "Install")
    assert "artalized.com/catalog" not in README


def test_every_pattern_of_test_files_in_the_readme_matches_a_file():
    patterns = re.findall(r"`(tests/[^`]*\*[^`]*)`", README)
    assert all(list(PACK_ROOT.glob(pattern)) for pattern in patterns), patterns


def test_changelog_has_a_dated_section_for_the_first_release_and_for_this_version():
    changelog = _document("CHANGELOG.md")
    assert "\n## 0.1.0 - 2027-01-01\n" in changelog
    dated_heading = rf"^## {re.escape(PACK_VERSION)} - \d{{4}}-\d{{2}}-\d{{2}}$"
    assert re.search(dated_heading, changelog, re.MULTILINE)


def test_changelog_names_every_pipeline():
    changelog = _document("CHANGELOG.md")
    pipelines = sorted(path.stem for path in (PACK_ROOT / "pipelines").glob("*.yaml"))
    assert pipelines
    assert [name for name in pipelines if f"`{name}`" not in changelog] == []


def test_security_policy_names_the_private_ways_to_report():
    security = _document("SECURITY.md")
    assert f"https://github.com/{REPOSITORY}/security/advisories/new" in security
    assert "security@artalized.com" in security


@pytest.mark.parametrize("name", ["CHANGELOG.md", "SECURITY.md"])
def test_readme_links_the_document(name):
    assert f"]({name})" in README


def test_readme_names_the_engine_end_to_end_test_files():
    assert "`tests/test_*_e2e_engine.py`" in README
    assert list(PACK_ROOT.glob("tests/test_*_e2e_engine.py"))
    assert list(PACK_ROOT.glob("tests/test_git_*_e2e_engine.py")) == []


def test_integrate_is_described_with_text_conflicts_only():
    pipeline = (PACK_ROOT / "pipelines" / "integrate.yaml").read_text()
    assert "collision" not in README.lower()
    assert "collision" not in pipeline.lower()
    assert "text conflicts" in README
    assert "text conflicts" in pipeline


def test_readme_says_that_optimize_keeps_what_is_not_committed():
    section = " ".join(_section(README, "Rewriting a branch's history").split())
    assert "What you have not committed stays as it is, staged or not" in section
    assert "merge, rebase, cherry-pick, revert or bisect" in section
    changelog = " ".join(_document("CHANGELOG.md").split())
    assert "`optimize` keeps the changes you have not committed" in changelog


def test_readme_says_that_rebase_keeps_what_is_not_committed():
    section = " ".join(_section(README, "Rebasing a branch").split())
    kept = "What you change in the checkout after the rebase has finished is kept as it is"
    assert kept in section
    while_running = "While the rebase runs and conflicts are being resolved, do not stage or edit"
    assert f"{while_running} files in that checkout" in section
    assert "merge, rebase, cherry-pick, revert or bisect" in section
    assert "Your branch and your files then stay as they are" in section
    released = " ".join(_changelog_section("0.2.0").split())
    kept = "`rebase` keeps the changes you make in the checkout after the rebase has finished"
    assert kept in released
    while_running = "While the rebase runs and conflicts are being resolved, do not stage or edit"
    assert f"{while_running} files there" in released


def test_readme_says_that_a_rebase_that_did_not_happen_fails_the_run():
    section = " ".join(_section(README, "Rebasing a branch").split())
    assert "A rebase that did not happen ends the run as failed, and nothing is pushed." in section
    assert "the run stops with git's own message and does not start the agent" in section
    assert "When the agent gives up on a conflict, your branch stays as it was." in section
    assert "One run works in a checkout at a time." in section
    assert "once the branch is gone the next run starts" in section
    released = " ".join(_changelog_section("0.2.0").split())
    assert "`rebase` ends as failed when the rebase did not happen" in released
    assert "the run stops with git's own message; it used to start the agent" in released
    assert "A second run in a checkout where a run is at work stops in its first step" in released


def test_the_rebase_agent_is_told_that_giving_up_fails_the_run():
    context = " ".join(_document("nodes/rebase/context.md").split())
    assert "A rebase that you aborted or left as it is does not get applied or pushed" in context
    assert "Never make the branch look rebased to avoid it" in context
    assert "or because the rebase is still in progress" in context


def test_the_rebase_agent_is_told_to_leave_work_that_is_not_its_own():
    context = " ".join(_document("nodes/rebase/context.md").split())
    assert "## Work that is not yours" in context
    assert "to get rid of a change or a file that you did not make" in context
    assert "`git rebase --abort` and `git rebase --skip` discard changes" in context
    assert (
        "Before every `git rebase --continue`, `--skip` and `--abort`, run `git status`" in context
    )
    assert "run none of them: leave the rebase as it is" in context


def test_the_rebase_agent_rebases_without_moving_other_branches():
    context = " ".join(_document("nodes/rebase/context.md").split())
    assert "`git -c rebase.updateRefs=false rebase origin/<target_branch>`" in context


def test_readme_says_that_a_rebase_that_lost_commits_is_not_applied():
    section = " ".join(_section(README, "Rebasing a branch").split())
    assert "A commit that is no longer there is accepted only when git can show that" in section
    assert "the target has a commit with the same patch" in section
    assert "whether the branch may go on without them is yours to decide" in section
    assert "A branch that had the target merged into it" in section
    assert "The check does not read how a conflict was resolved" in section
    changelog = " ".join(_document("CHANGELOG.md").split())
    assert "`rebase` does not apply a rebase that lost commits" in changelog
    assert "it used to push the branch without them" in changelog


def test_readme_says_what_stops_a_rebase_before_it_starts():
    section = " ".join(_section(README, "Rebasing a branch").split())
    assert "when the target branch is not on `origin`" in section
    assert "is in the place of a file that the rebase writes" in section
    assert "Two runs that are started at the same moment take turns" in section
    changelog = " ".join(_document("CHANGELOG.md").split())
    assert "`rebase` stops in its first step when the target branch is not on" in changelog
    assert "an ignored file is in the place of a file that the rebase writes" in changelog
    assert "started at the same moment no longer stop each other" in changelog


def test_the_rebase_agent_is_told_when_a_commit_may_be_skipped():
    context = " ".join(_document("nodes/rebase/context.md").split())
    assert "only when the target already holds all of its change" in context
    assert "name every commit you skipped in your report" in context
    assert "Never merge the target into the branch" in context


def test_the_rebase_agent_is_told_how_to_finish_a_resolved_commit():
    context = " ".join(_document("nodes/rebase/context.md").split())
    assert "finish a resolved commit with `git rebase --continue` only" in context
    assert "Never use `git commit` or `git commit --amend` there" in context
    assert "`git -c core.commentChar=';' rebase --continue`" in context


def test_readme_says_what_land_update_and_optimize_leave_alone():
    landing = " ".join(_section(README, "Landing and updating a branch").split())
    assert (
        "when a merge, rebase, cherry-pick, revert, patch series or bisect is in progress where "
        "the branch is written" in landing
    )
    assert "takes back only the merge or rebase that it started itself" in landing
    assert "A rebase can also conflict at a single commit" in landing
    assert "everything is left in place" in landing
    assert "2.38 for a merge and 2.40 for a rebase" in landing
    assert "One case is not covered" not in landing
    rewriting = " ".join(_section(README, "Rewriting a branch's history").split())
    assert "For a branch that is only on `origin`, `optimize` stops in its first step" in rewriting
    assert "A branch of your own with that name is never deleted" in rewriting
    assert "`git worktree move`" in rewriting
    released = " ".join(_changelog_section("0.2.0").split())
    assert "`land` and `update` stop when a merge" in released
    assert "`optimize` no longer deletes a branch of your own" in released
    assert "it leaves the merge or rebase in place and says how to end it" in released
    assert "is still discarded" not in released


def test_readme_says_when_the_checkout_is_not_put_back_and_what_is_in_the_way():
    landing = " ".join(_section(README, "Landing and updating a branch").split())
    assert "when a file that git does not track in that checkout is in the place of a file that the run writes" in landing
    assert "move them out of the checkout, then run again" in landing
    assert "the run still ends as done: the write is not taken back" in landing
    assert "It leaves the checkout where it is and says so, with the command that goes back" in landing
    assert "after a rebase or a bisect that you started there, it is on a commit" in landing
    assert "an ignored file that you create in such a place after that" in landing
    assert "A tag with the same name as a branch changes nothing: the branch is used" in landing
    assert "merge commit then names that branch in full, as `refs/heads/<name>`" in landing
    released = " ".join(_changelog_section("0.2.0").split())
    assert "`land` and `update` say where they left the checkout" in released
    assert "is in the place of a file that the run writes" in released
    assert "`land`, `update` and `clean-up` use the branch when a tag has the same name" in released


def _unreleased() -> str:
    return _changelog_section("Unreleased")


def test_the_changelog_names_the_file_in_a_submodule_inside_a_submodule():
    assert "a file that only a submodule inside a submodule holds" in _unreleased()


def test_readme_says_what_commit_does_before_it_switches_to_another_branch():
    committing = " ".join(_section(README, "Committing").split())
    assert "first switches the checkout to that branch and takes your changes along" in committing
    assert "has to be a branch that exists locally or on a remote" in committing
    assert "the remote that `checkout.defaultRemote` names, then `origin`" in committing
    assert "for a tag or a commit the run stops" in committing
    assert "also stops during a merge or cherry-pick" in committing
    assert "`commit` for another branch also stops during a merge or cherry-pick" in _unreleased()
    assert "the commits are made on the branch, and the branch is pushed" in committing
    assert "is in the place of a file of that branch" in committing
    assert "deletes what only the folder of a submodule holds" in committing
    assert "`commit` stops before it switches to the branch of the run" in _unreleased()
    assert "`commit` makes the commits on the branch, and pushes it" in _unreleased()


def test_readme_says_when_integrate_stops_over_a_file_and_what_a_tag_changes():
    integrating = " ".join(_section(README, "Integrating several branches").split())
    assert "The run stops in its first step, with nothing merged" in integrating
    assert "in the place of a file that merging one of the branches would write" in integrating
    assert "The fast-forward looks again right before it writes" in integrating
    assert "what only the folder of a submodule holds is never deleted" in integrating
    assert "A run with `check_only` writes nothing and is not stopped" in integrating
    assert "A tag with the same name as a branch changes nothing: the branch is merged" in integrating
    assert "`integrate` stops in its first step when a file that git does not track" in _unreleased()
    assert "`integrate` merges the branch when a tag has the same name" in _unreleased()


def test_readme_says_that_optimize_rewrites_the_branch_and_not_a_tag():
    rewriting = " ".join(_section(README, "Rewriting a branch's history").split())
    assert "A tag with the same name as the branch or as its target changes nothing" in rewriting
    assert "`optimize` rewrites the branch when a tag has the same name" in _unreleased()


def test_readme_says_what_commit_does_when_a_hook_fails_after_the_switch():
    committing = " ".join(_section(README, "Committing").split())
    assert "reports a hook that fails as a failed switch" in committing
    assert "says which branch the checkout is on now and which command goes back" in committing
    assert "`commit` says where the checkout is when a `post-checkout` hook fails" in _unreleased()


def test_readme_says_what_commit_does_about_submodules_that_git_moves_along():
    committing = " ".join(_section(README, "Committing").split())
    assert "With `submodule.recurse` set in your git configuration" in committing
    assert "when a submodule that the switch would move holds any of these" in committing
    assert "Without the setting a switch leaves every submodule as it is" in committing
    assert "With `submodule.recurse` set, `commit` stops before it switches" in _unreleased()


def test_readme_says_what_a_new_integrate_run_removes():
    integrating = " ".join(_section(README, "Integrating several branches").split())
    assert "removes only the worktrees and briefing files that runs of `integrate` left" in integrating
    assert "A folder, a file or a worktree of your own in that folder is left as it is" in integrating
    assert "`integrate` removes only what its own runs left under" in _unreleased()


def test_readme_says_how_a_printed_push_command_names_the_branch():
    committing = " ".join(_section(README, "Committing").split())
    assert "names the branch in full, as `refs/heads/<branch>`" in committing
    assert "print for you name the branch as `refs/heads/<branch>`" in _unreleased()
    assert "`rebase` pushes the branch when a tag has the same name" in _unreleased()
