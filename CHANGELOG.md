# Changelog

## Unreleased

- `rebase` does not apply a rebase that lost commits. When conflicts were resolved and a commit
  of your branch is no longer there, the run goes on only if git can show that nothing of it is
  lost, and names the commit. Otherwise it ends as failed, lists the commits and
  gives the commands that apply the rebase by hand; it used to push the branch without them. A
  branch that had the target merged into it is not applied either
- `rebase` stops in its first step when the target branch is not on `origin`; it used to fail with
  git's own message after it had switched the checkout. It stops before it changes anything when
  an ignored file is in the place of a file that the rebase writes; git used to overwrite it
- Two `rebase` runs that are started at the same moment no longer stop each other: one goes on.
  The message for a `<branch>-rebase` branch that is in the middle of a rebase says to wait for
  the run that works there
- `rebase` no longer pushes when you answer "no" at its push approval: the run ends as failed,
  with the branch rebased in your repository only
- `land` and `update` also stop for a file that only a submodule inside a submodule holds, when a
  file takes the place of the outer submodule; it used to be deleted
- `commit` stops before it switches to the branch of the run when a file that git does not track,
  for example an ignored one, is in the place of a file of that branch. Git used to overwrite or
  delete it, and to delete what only the folder of a submodule held
- `commit` makes the commits on the branch, and pushes it, when a tag has the same name. For a name
  that is a tag or a commit it stops; it used to make the commits on no branch and say that you
  were on none
- `commit` for another branch also stops during a merge or cherry-pick; it used to switch, drop
  the merge in progress and commit the merged files as an ordinary commit
- `commit` says where the checkout is when a `post-checkout` hook fails after the run switched the
  branch or left your main branch. It used to say "Nothing was changed" on the new branch, or to
  end without a message of its own
- With `submodule.recurse` set, `commit` stops before it switches to the branch of the run when a
  submodule that git would move along holds uncommitted changes, a commit that your branch does
  not record, or a file in the place of a file of its new commit. Git used to discard them
- `integrate` stops in its first step when a file that git does not track is in the place of a file
  that merging one of the branches would write in the checkout of the target; it used to fail at
  the end, after every merge and test. It no longer deletes what only the folder of a submodule
  holds when a file takes the place of the submodule
- `integrate` merges the branch when a tag has the same name; it used to merge the commit of the tag
  under the name of the branch
- `integrate` removes only what its own runs left under `.worktrees/artalized-integrate/`. A new
  run used to delete every folder there, also a folder or a worktree of your own
- `optimize` rewrites the branch when a tag has the same name as the branch or as its target. It
  used to stop and say that the branch has no commits or had moved, or to rewrite commits of the
  target along with those of the branch
- The push commands that `commit`, `integrate`, `optimize` and `rebase` print for you name the
  branch as `refs/heads/<branch>`, and so does the command of `rebase` that moves your branch to
  the rebased commits. Git refused the short names when a tag had the same name
- `rebase` pushes the branch when a tag has the same name; the push used to fail after the branch
  was rebased in your repository

## 0.2.0 - 2027-01-02

- `integrate` uses one name, "text conflicts", for what its first report shows: in the list of trial
  merges, in the merge order and in the label of the `check_only` input
- `optimize` keeps the changes you have not committed when it rewrites the branch you are on; it
  used to discard them. It stops when a merge, rebase, cherry-pick, revert or bisect is in progress
  on that branch, or when the branch got new commits during the run
- `clean-up` deletes a branch that its parent took with a merge commit; it used to keep it. It keeps
  a merged branch that other branches still build on or that work lands in
- A run of `integrate` that cannot ask for approval says that the target is unchanged and names the
  branch that holds the tested result
- Where the agent repaired a conflicted test file, the report of `integrate` says what was checked:
  recognized test names only, or nothing
- The notes of a release list what the release changed and give the install steps of the
  README, with `artalized pack add`. They used to give steps that the README no longer has
- `rebase` keeps the changes you make in the checkout after the rebase has finished; its last step
  used to discard changes to tracked files. While the rebase runs and conflicts are being
  resolved, do not stage or edit files there. It stops when a merge, rebase, cherry-pick, revert or
  bisect is in progress in the checkout, when you switched branches, or when the branch got new
  commits during the run
- `land` and `update` stop when a merge, rebase, cherry-pick, revert, patch series or bisect is in
  progress where they write; they used to switch the branch under it, and a failed run could abort
  it. A failed run takes back only its own merge or rebase and puts a detached HEAD back on its
  commit. When that would discard a change made in the meantime, it leaves the merge or rebase in
  place and says how to end it
- `optimize` no longer deletes a branch of your own that is named `<branch>-optimize`: it stops and
  asks you to rename it. For a branch that exists only on `origin` it stops in its first step and
  names the command that creates the local branch; it used to fail at the end
- `rebase` ends as failed when the rebase did not happen; it used to report success and push the
  unchanged branch when the agent gave up on a conflict. When `git rebase` fails on something
  other than a conflict, the run stops with git's own message; it used to start the agent. A
  second run in a checkout where a run is at work stops in its first step; it used to take over
  the first run, which then rebased the wrong branch
- `land` and `update` say where they left the checkout when they cannot put it back after a write
  that succeeded, and give the command that goes back. They used to end without a word, and a
  merge that you had started in the meantime was dropped
- `land` and `update` stop before they change anything when a file that git does not track, for
  example an ignored one, is in the place of a file that the run writes. Git used to
  overwrite or delete it
- `land`, `update` and `clean-up` use the branch when a tag has the same name. `land` and `update`
  used to say that the branch does not exist, or took another parent for it
- A release attaches `git-ops.versions.json`, the list of every released version with the
  Artalized range it supports and its signed declaration

## 0.1.0 - 2027-01-01

The first release, for Artalized 0.1.

- `commit` groups the changes of the working tree into atomic conventional commits and pushes them.
  By default, commits made while you are on the main branch are put beside the branch and are not
  pushed
- `rebase` rebases a branch onto its target, and an agent resolves conflicts
- `optimize` rewrites the history of a branch into clean conventional commits, and verifies that the
  tree is unchanged
- `land` lands one branch in its parent branch, after a dry run, your tests and an AI review
- `update` brings the parent's commits into one branch, with the same checks
- `clean-up` deletes local branches that were squashed into their parent branch, and prints the
  command that brings each one back
- `integrate` merges several branches into a target one at a time and tests after each merge. The
  target moves only after you approve the report
- The release is signed with the Artalized publisher key, and `artalized pack add` verifies the
  signature before anything is unpacked
