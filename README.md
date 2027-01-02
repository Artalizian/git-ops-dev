# git-ops

[![Test status](https://github.com/Artalized/git-ops/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/Artalized/git-ops/actions/workflows/ci.yml?query=branch%3Amain)

Git automation pipelines for [Artalized](https://github.com/Artalized/artalized). This pack is developed and released on its own
schedule, independently of the platform, and installs into a workspace as a signed pack artifact.

| Pipeline | What it does |
| --- | --- |
| `commit` | Groups the working-tree changes into atomic conventional commits and pushes them. |
| `rebase` | Rebases a branch onto its target, with an agent resolving conflicts. A branch that is open in a worktree inside the project is rebased in that worktree. |
| `optimize` | Rewrites a branch's history into clean conventional commits, verifying the tree is unchanged. |
| `land` | Lands one branch in its parent branch, after a dry run, your tests and an AI review. |
| `update` | Brings the parent's commits into one branch, with the same checks. |
| `clean-up` | Deletes local branches whose work is already in their parent branch. |
| `integrate` | Merges several branches into a target one at a time, testing after each merge. |

Run one by its name, for example `ai commit`, or as `git-ops:commit` when another pack has a
pipeline of the same name.

## Committing

`ai commit` runs without questions. If you staged something, only that is committed, also when it
is one part of a file; otherwise all your changes are. An agent sorts them into separate commits
and writes the messages; scripts make the commits, check the messages and push.

Nothing is committed on your main branch by accident. When you are on it, the commits are made
beside the branch and are not pushed, and the summary shows the command that puts them on a new
branch. The main branch is `mainline_branch` in `.artalized/config.json`. Without that setting it is
`main` or `master`, or else the default branch of `origin`. `rebase` and `optimize` use the same
rule for their target. To commit and push on the main branch itself, set this:

```json
{"mainline_commit_guard_fallback": "allow"}
```

A run that is started for another branch than the one you are on first switches the checkout to that
branch and takes your changes along. The name has to be a branch that exists locally or on a remote:
the remote that `checkout.defaultRemote` names, then `origin`, otherwise the only remote that has
it; for a tag or a commit the run stops. It also stops during a merge or cherry-pick; finish or
abort that first. A tag with the same name as the branch changes nothing: the commits are made on
the branch, and the branch is pushed. The run also stops, with nothing changed, when a file that git
does not track in the checkout is in the place of a file of that branch. Git overwrites such a file
without asking when it is ignored, and deletes what only the folder of a submodule holds when a file
takes the place of the submodule. The message names the files: move them out of the checkout, then
run again. A file that is the same on both branches is not written by the switch and does not stop
the run.

With `submodule.recurse` set in your git configuration, git moves the submodules along with a
switch, and it does not look first: it drops uncommitted changes in a submodule, leaves a commit
there that your branch does not record, and overwrites a file that the submodule does not track. The
run stops before the switch, with nothing changed, when a submodule that the switch would move holds
any of these, and names them. A submodule of your checkout that is at the same commit on both
branches is not moved. Once git moves a submodule, it also resets every submodule inside it, at
every depth, so the run looks into all of those. A submodule that only the branch of the run has
counts too, and so does a file in its folder when git would write a file there. Git does not touch a
submodule that is not active or that has no entry in `.gitmodules`, so work in one does not stop the
run. Without the setting a switch leaves every submodule as it is.

Git runs your `post-checkout` hook after a switch is done, and reports a hook that fails as a failed
switch. The run stops then, and says which branch the checkout is on now and which command goes
back; nothing is committed. Run `commit` again to commit there. The same holds when the run leaves
your main branch.

The steps run in Artalized's sandbox, which holds none of your logins. The engine pushes for them over
SSH, with your own SSH setup. When `origin` is an `https` address, `commit` makes the commits and
prints the push command for you, and `integrate` does the same after you approved the result. `rebase`
and `optimize` fetch first, so they stop and name the address.

A push command that a run prints names the branch in full, as `refs/heads/<branch>`: git refuses
the short name when a tag has the same name.

## Rebasing a branch

`rebase` works in the checkout that holds the branch: the project folder, or the worktree the
branch is open in. It switches that checkout to the branch, builds the rebased commits on a branch
named `<branch>-rebase`, and at the end moves your branch to them and deletes `<branch>-rebase`.

It starts only in a checkout with nothing uncommitted and no untracked files, and it checks that
again right before the rebase itself. What you change in the checkout after the rebase has
finished is kept as it is, staged or not: the last step moves the branch without writing a file.
While the rebase runs and conflicts are being resolved, do not stage or edit files in that
checkout: an edit there can stop the run, and a staged file can end up in a rebased commit.

It also stops before it changes anything when the target branch is not on `origin` or this clone
does not fetch it, and when a file that git does not track, for example an ignored one, is in the
place of a file that the rebase writes. Git would overwrite such a file without asking.

It stops when a merge, rebase, cherry-pick, revert or bisect is in progress in the checkout, when
you switched the checkout to another branch, or when the branch got new commits during the run.
Your branch and your files then stay as they are, and the message says how to go back and run
again.

A rebase that did not happen ends the run as failed, and nothing is pushed. When `git rebase`
fails on something other than a conflict, such as a missing committer identity, a hook that
refuses or a lock that is held, the run stops with git's own message and does not start the
agent. When the agent gives up on a conflict, your branch stays as it was.

When conflicts were resolved, the last step compares the rebased commits with the commits of your
branch before it moves anything. A commit that is no longer there is accepted only when git can
show that nothing of it is lost: the target has a commit with the same patch (or the rebased
branch has one), or every file that the commit touched has no conflict with the target, was not
moved or deleted by the target and is, on the rebased branch, exactly what merging your branch
into the target gives. A file that your branch renamed later must pass this under its new name
too. The run then names the commits that are no longer there as commits of their own. Otherwise
it ends as failed with the list of those commits, and nothing is pushed: whether the branch may
go on without them is yours to decide, and the message gives the commands that apply and push the
rebase by hand. A branch that had the target merged into it, instead of being rebased, is not
applied either. The check does not read how a conflict was resolved; review the rebased commits
as you would review any change. Its second test needs Git 2.38.

One run works in a checkout at a time. A second run stops in its first step, with nothing
changed, for as long as the `<branch>-rebase` branch of the first exists. A run that stopped
leaves that branch behind: the message names the commands that go back, and once the branch is
gone the next run starts. Two runs that are started at the same moment take turns in their first
steps, so that one of them goes on and the other stops.

## Rewriting a branch's history

`optimize` replaces the commits of a branch with clean conventional commits that hold the same
files. Only the commits change. What you have not committed stays as it is, staged or not, also
when you are on the branch that is rewritten, and so do untracked files, ignored files and your
stashes.

It stops, and changes nothing of yours, when a merge, rebase, cherry-pick, revert or bisect is in
progress on the branch, or when the branch got new commits during the run. Finish or abort the
operation, then run `optimize` again.

A tag with the same name as the branch or as its target changes nothing: the branch is rewritten,
from where it left the target branch.

The branch has to exist locally. For a branch that is only on `origin`, `optimize` stops in its
first step and names the `git branch` command that creates it. By default the new commits are built
on a scratch branch named `<branch>-optimize`, in a worktree inside `.git`, and `optimize` deletes
that branch only while it is checked out there. A branch of your own with that name is never
deleted: `optimize` stops in its first step and asks you to rename it. To keep commits that you made
in the scratch worktree, rename its branch with `git branch -m` or move the worktree with
`git worktree move` before the next run.

## Landing and updating a branch

`land` and `update` find the parent branch and the merge strategy from rules, so you only
name the branch. They stop before the tests and the review when the write is not possible: on a
conflict, on uncommitted changes, when a merge, rebase, cherry-pick, revert, patch series or bisect
is in progress where the branch is written, or when a worktree is out of reach. A branch that is
open in a worktree inside the project is written there. The result stays on your local branches.

They also stop, with nothing changed, when a file that git does not track in that checkout is in
the place of a file that the run writes. Git overwrites such a file without asking
when it is ignored, and deletes it when the checkout moves on. The message names the files: move
them out of the checkout, then run again. The run looks right before it writes: an ignored file
that you create in such a place after that, before Git has switched or merged, is still
overwritten.

The write looks again right before it starts, because an approval can take a while. A rebase can
also conflict at a single commit although the two branches merge cleanly; that is found only during
the write. When the write fails, it takes back only the merge or rebase that it started itself and
puts your checkout back where it was, also when that was a detached HEAD. A change that you have not
committed stays. When git cannot take the merge or rebase back without discarding such a change, or
when more is staged than the run put there, everything is left in place, and the run names the
directory and the command that ends it. When a change is only in the way of putting the checkout
back, the run says where it left the checkout. The check of what is staged needs Git 2.38 for a
merge and 2.40 for a rebase that stopped at a commit; with an older Git a staged change is discarded
there.

After a write that succeeded, the project folder is put back on the branch you were on. When you
started a merge or another operation there in the meantime, or when git refuses the switch, the run
still ends as done: the write is not taken back. It leaves the checkout where it is and says so,
with the command that goes back. The checkout is then normally on the branch that the run wrote;
after a rebase or a bisect that you started there, it is on a commit, which the message names.

The AI review sees the commits, the changed files and the diff, up to about 60 KB. It is told which
files were left out. For an update it judges whether the two branches clash, and does not review the
parent's commits again.

| Input | Meaning |
| --- | --- |
| `branch_id` | The branch to land or update |
| `approval` | When to ask you first: `when_unsure` (default) asks when the review's confidence is below the threshold, `always`, or `never` |

A tag with the same name as a branch changes nothing: the branch is used. Only the message of a
merge commit then names that branch in full, as `refs/heads/<name>`.

The rules are in [`scripts/topology.json`](scripts/topology.json): the branch types with their name
pattern, parent and strategy. Override any key in `.artalized/branch-ops.json`, for example:

```json
{
  "parents": {"task/login-form": "milestone/v2-auth"},
  "testCommand": "npm test",
  "confidenceThreshold": 0.9
}
```
[Branch Atlas](https://github.com/Artalized/branch-atlas), an Artalized add-on, includes a pinned copy of these two pipelines and `clean-up`, and draws its graph
from the same rules. Change them here; Atlas takes a newer version with its `tool/git_ops.py`.

## Deleting merged branches

`clean-up` takes the input `branches`: local branches, separated by spaces. It judges each one again
right before deleting it, and prints the command that brings it back. Nothing on a remote is deleted.

It deletes a branch only when its parent has taken it. The strategy of the branch's type decides how
that is judged:

- `squash`: a merge would change nothing, or one commit of the parent made exactly the branch's
  change and no later one undid it. A new branch without commits passes too.
- Any other strategy, such as `merge`: every commit of the branch is in the parent, and the branch's
  tip is not on the parent's first-parent history, which is what `git merge --no-ff` leaves.
  - A branch that the parent was fast-forwarded to is kept, and so is a new branch while its tip is
    on the parent's first-parent history.
  - A new branch whose tip came into the parent through a merge counts as merged. It has no commits
    to lose.
  - A merge commit that was later reverted still counts, because the commits stay in the parent's
    history.
  - The branch is also kept while another branch has it as its parent, or has unfinished work on top
    of its commits.
- A type without a strategy, the trunk, is never deleted.

Each line of the output says what was found:

```text
Deleted release/1.5, whose commits master has through a merge commit. To bring it back: git branch release/1.5 1a2b3c4
Kept release/2.0: master has no merge commit for it, so it is new or was fast-forwarded
Kept hotfix/crash: release/2.1 builds on it
Kept develop: it is a branch that others land in by the rules
```

It also keeps a branch that is open in any working tree, a branch that the rules name as one that
others land in (the trunk, `develop`, and every branch that `parents` names as a parent), and the
long-lived ones, which are `requirements` unless `.artalized/branch-ops.json` says otherwise:

```json
{"longLived": ["requirements", "docs-site"]}
```

## Integrating several branches

`integrate` works in any git repository. It first trial-merges each branch with the target and
each pair of branches, and fixes the merge order: a branch that contains another comes after it,
then fewest text conflicts, fewest changed files and name. It then merges on a new `artalized-integrate/...`
branch in a worktree of its own, tests after each merge and once on the final result, and
fast-forwards the target only after you approve the report. Pushing is asked separately.

| Input | Meaning |
| --- | --- |
| `branches` | The branches, separated by spaces, commas or lines |
| `target_branch` | Default: `mainline_branch` in `.artalized/config.json`, else the repository's trunk |
| `resolve` | `agent` (default) lets an agent repair a conflict or a failing merge; `off` sets the branch aside |
| `check_only` | Stop after the report of text conflicts and merge order |

Name your tests in `.artalized/integrate.json` and commit it to the target:

```json
{"tests": [{"name": "engine", "command": "cd pipeline && uv run pytest", "paths": ["pipeline/**"]}]}
```

An entry is a `name`, a `command` and, optionally, `paths` (it then runs after a merge that changes
one of them, and always on the final result) and `timeout_seconds` (default 900). The list is read
from the target's commit, so a branch cannot change the commands that judge it. Without a list, the
pipeline looks for a test command in `Makefile`, `package.json`, `pyproject.toml`, `Cargo.toml`,
`go.mod` and `pubspec.yaml` at the root and asks you to confirm it.

- An entry that already fails on the unchanged target is not counted against a branch, but the
  result is offered for approval only when every entry passes on it.
- A run that cannot ask approves nothing, and needs a committed test list. It leaves the target
  unchanged. When the final tests pass and something was merged, it ends with a message that names
  the `artalized-integrate/...` branch that holds the tested result. To apply it, run `integrate`
  again where it can ask, or fast-forward the target by hand:
  `git switch <target> && git merge --ff-only <branch>`, then `git branch -d <branch>`. A pipeline
  that calls `integrate` ends with this run unless the call declares `capture_ending: [completed]`.
- Merge and commit hooks are skipped; the tests are what judges a merge.
- A repair is part of its merge commit; the report shows the agent's change as a diff of its own.
  An agent that states no change declines: the branch is set aside and its summary is the reason.
- A command such as `make test` is still defined by files that a branch can change. The report
  names each branch's changes to such files and to test files.
- The agent only reads; a script applies the changes it answers with. It may not change files that
  define what the tests run (`.artalized/`, Makefiles, `package.json`, `pyproject.toml` and the
  like, and the scripts the commands name) or test files that did not conflict. A conflict in such
  a command file, and a conflict without markers (binary, or changed on one side and deleted on the
  other), sets the branch aside.
- A conflicting test file must keep the tests of both sides by name. Names are only checked where
  they are recognized (Python, Go, Rust, JavaScript/TypeScript, Dart) and not in every form: a
  `test.each` title, for example, is not. Weakened assertions are not detected. Above the agent's
  diff of such a file the report says "their assertions are not compared", or, where no test names
  were recognized, "neither the tests nor their assertions were compared"; read that diff.
- Only the approved commit is pushed.
- Where the target is open in a checkout, the fast-forward writes its files there. The run stops in
  its first step, with nothing merged, when a file that git does not track in that checkout is in
  the place of a file that merging one of the branches would write, and names that branch. The
  fast-forward looks again right before it writes. So a file of yours that git ignores is never
  overwritten, and what only the folder of a submodule holds is never deleted. The message names the
  files: move them out of the checkout, then run again. A run with `check_only` writes nothing and is
  not stopped.
- A tag with the same name as a branch changes nothing: the branch is merged. A name that no local
  branch has is read as git reads it, so a tag, a commit or `origin/<branch>` can be merged too.
- A cancelled run, and a run whose agent step failed (no assistant login, for example), leave the
  worktree under `.worktrees/artalized-integrate/`. Continuing the failed run uses it again; a new run
  removes it. A new run removes only the worktrees and briefing files that runs of `integrate` left
  there. A folder, a file or a worktree of your own in that folder is left as it is.
- Tools in your home folder (`uv`, `npm`, `cargo`) need `artalized project tools approve` first.

## Install

Run these commands in your repository, with the Artalized server running:

```bash
# 1. Register the repository with Artalized. Skip this line if you did that before, for example with
#    `ai --register`.
artalized project add

# 2. Trust the Artalized publisher key in this project.
cat > "$(artalized project root)/trusted-publishers.json" <<'EOF'
{
  "version": 1,
  "publishers": {
    "artalized": {
      "name": "Artalized",
      "public_key": "ed25519:3vWMoiJD/Myt62mpFIuiBxyAkkWevVcnigIIzdTEMuQ="
    }
  }
}
EOF

# 3. Install the release and register its pipelines.
artalized pack add https://github.com/Artalized/git-ops/releases/download/v0.2.0/git-ops-0.2.0.declaration.json
```

`artalized pack add` checks the digest and the signature before anything is unpacked and prints
`signature of artalized verified`. Now `ai commit` runs `git-ops:commit`. The AI steps of the pack
use this machine's Claude Code login without a further command, because Artalized signed the
release.

If the project already has a `trusted-publishers.json`, add the `artalized` entry to it by hand
instead of running step 2, which replaces the file.

The address in step 3 is the declaration of a
[release](https://github.com/Artalized/git-ops/releases). Each release attaches
`git-ops-<version>.tar.gz` and `git-ops-<version>.declaration.json`, which is signed with the
Artalized publisher key. The manifest's `supported_artalized_version` names the platform releases
the pack supports; an install on a platform outside that range is refused.

`artalized pack add git-ops`, with the name alone, asks a pack catalog instead of the
release. The command line up to 0.1.1 has no catalog that answers unless you name one, so use the
address there.
[Adding a published pack](https://github.com/Artalized/artalized/blob/master/doc/configuration.md#adding-a-published-pack-artalized-pack-add)
in the Artalized guide says when the name works.
[Released packs](https://github.com/Artalized/artalized/blob/master/doc/installation.md#released-packs-git-ops-and-github-ops)
covers a workspace that keeps its `.artalized` folder in the repository, for example in CI.

## Repository layout

The pack content sits at the repository root (`manifest.json`, `contracts/`, `pipelines/`,
`nodes/`, `bindings/`, `scripts/`, `mock-workflows/`). `tests/` holds the pack's own tests and
`release/` its release tooling; neither is part of the released artifact.

## Tests

```bash
uv run pytest
```

- **Script tests** run the node scripts directly and need only git, bash and Python.
- **Engine tests** validate the pipelines with the artalized engine and need `artalized_pipeline`
  importable, for example `uv run --with-editable <artalized checkout>/pipeline pytest`. They
  skip without it.
- **Engine end-to-end runs** (`tests/test_*_e2e_engine.py`) additionally drive artalized's own
  e2e harness, so they need `ARTALIZED_CHECKOUT` set to an artalized source checkout and skip
  without it.

GitHub runs all of them once per Artalized release: against the oldest Artalized release that
`supported_artalized_version` in `manifest.json` allows, and against the newest published release
inside that range. `.github/scripts/supported_artalized_versions.py` prints them.

## Releasing

Bump `version` in `manifest.json`, put the new version in the address under
[Install](#install), turn the `## Unreleased` heading of [CHANGELOG.md](CHANGELOG.md) into
`## <version> - <date>`, commit and push, then run:

```bash
ARTALIZED_CATALOG_URL=<catalog> ARTALIZED_CATALOG_TOKEN_FILE=<token file> release/release.py
```

The script builds the artifact, signs its declaration with `artalized-engine sign-pack` (the private
key is read from `ARTALIZED_PUBLISHER_KEY`, default `~/.artalized-secrets/artalized-publisher.key`,
and never lives in a repository), creates the `v<version>` GitHub Release with the artifact, the
declaration and the version list attached, and republishes the pack's artalized-catalog entry.
`release/release.py --dry-run` builds and signs without publishing;
`release/release.py --catalog-only` resubmits an existing release to a catalog. Without
`ARTALIZED_CATALOG_URL` or `--catalog-url`, the catalog step is skipped.

The release notes carry the version's section of the changelog, the [Install](#install) section as
it is written here, and the signed declaration. The script publishes nothing while the changelog has
no section `## <version> - <date>`, while it still lists changes under `## Unreleased`, while the
address under Install is not the one of this version, or while an earlier release cannot be read.

Every release made this way also attaches `git-ops.versions.json`, the version list: each released
version with the Artalized range it supports and its signed declaration, the newest first. The
script builds the list from the published releases of this repository, without drafts and
prereleases, and marks the release with the highest version as the latest one, so
`https://github.com/Artalized/git-ops/releases/latest/download/git-ops.versions.json` answers with
the newest list. After a release of a lower version, the script replaces the list on the release
with the highest version and marks that one as the latest again; the address can be missing for that
moment. `release/release.py --version-list-only` builds the list again and puts it on the release
with the highest version and marks that one as the latest, for example after a release was deleted
or when replacing the list failed. The version in `manifest.json` must be `MAJOR[.MINOR[.PATCH]]`
without a suffix, and a release with a tag that is not `v` followed by such a version is not listed.

A release is made with `release/release.py` on the maintainer's machine. GitHub Actions runs the
tests on every pull request, on every push to `main` and once a week on `main`; it makes no
release.

## Changes and security

[CHANGELOG.md](CHANGELOG.md) lists what each release changed. [SECURITY.md](SECURITY.md) says how
to report a vulnerability privately.

## License

Apache License 2.0, see [LICENSE](LICENSE).
