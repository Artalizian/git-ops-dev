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
#
# Shared helpers for the optimize node scripts, which build the rewritten
# history outside the caller's working tree. Sourced — not executed. Provides:
#   - the shared state-file path (anchored to the repository's COMMON git dir so
#     every node, whether running from the caller's tree or the scratch
#     worktree, reads/writes the same file)
#   - target-ref resolution that tolerates a repository with no `origin` remote
#   - the scratch worktree path, and the test that tells optimize's own scratch
#     branch from a branch of the user's that has the same name
#   - a checked-out-elsewhere guard
#   - detection of a git operation in progress on a branch
#
# No `set -e` here; callers own their own shell options.

# Absolute path to the shared optimize state file. Anchored to the common git
# dir so the value is stable regardless of which worktree the caller is in.
optimize_state_file() {
    local common_dir
    common_dir=$(git rev-parse --path-format=absolute --git-common-dir)
    printf '%s/optimize.state\n' "${common_dir}"
}

# Resolve the ref to optimize a branch against. Prefers the remote-tracking
# `origin/<target>` when it exists (the historical behaviour); falls back to
# the local `<target>` branch when no such remote ref is present (e.g. a
# sandbox or any repository with no `origin` remote). Prints the resolved ref
# name on stdout; returns non-zero when neither exists.
resolve_target_ref() {
    local target="$1"
    if git rev-parse --verify --quiet "refs/remotes/origin/${target}" >/dev/null; then
        name_for_git "origin/${target}" "refs/remotes/origin/${target}"
        return 0
    fi
    if git rev-parse --verify --quiet "refs/heads/${target}" >/dev/null; then
        name_for_git "${target}" "refs/heads/${target}"
        return 0
    fi
    return 1
}

# Print the name to give git for the ref <full name>: its short name where git
# reads that as this ref, and the full name where something else has the short
# name too. Git reads a tag before a branch of the same name.
# Args: $1 = short name, $2 = full ref name.
name_for_git() {
    local short_name="$1"
    local full_name="$2"
    if [[ "$(git rev-parse --symbolic-full-name "${short_name}" 2>/dev/null)" == "${full_name}" ]]; then
        printf '%s\n' "${short_name}"
    else
        printf '%s\n' "${full_name}"
    fi
}

# Print the local branch that <name> means: the name itself, or the branch
# behind git's `heads/<name>`. Prints <name> unchanged when no local branch has
# it, so that the caller's own check says what is missing.
# Args: $1 = the name the caller gave.
local_branch_named() {
    local given="$1"
    local named
    named=$(python3 "$(dirname "${BASH_SOURCE[0]}")/../../../scripts/local_branch.py" "${given}")
    printf '%s\n' "${named:-${given}}"
}

# Print the worktree path that currently has <branch> checked out, or nothing
# when the branch is not checked out in any worktree. Used to detect and refuse
# operations that would collide with a linked worktree.
worktree_holding_branch() {
    local branch="$1"
    git worktree list --porcelain | python3 -c '
import sys
branch = sys.argv[1]
path = None
for line in sys.stdin:
    line = line.rstrip("\n")
    if line.startswith("worktree "):
        path = line[len("worktree "):]
    elif line == "branch refs/heads/%s" % branch:
        print(path)
        break
' "${branch}"
}

# Absolute path of the caller's own worktree top level (the working tree the
# pipeline scripts run in). Used to distinguish "source branch is checked out in
# MY tree" (allowed — apply moves only the ref) from "checked out in ANOTHER
# worktree" (refused).
caller_worktree_path() {
    git rev-parse --show-toplevel
}

# Print the name of the git operation that is in progress on <branch> in the
# working tree at <worktree>, or nothing when there is none. A merge, a
# cherry-pick, a revert and `git am` work on the branch that is checked out. A
# rebase and a bisect detach HEAD, so the branch they work on is read from
# what they recorded when they started. Moving the branch while one of them is
# open would leave it pointing at history that is no longer on the branch.
# A bisect of <branch> is reported first: another operation can be stopped on
# top of the HEAD it detached, and would otherwise hide it.
#
# Args: $1 = working tree path, $2 = branch name.
operation_in_progress_on_branch() {
    local worktree="$1"
    local branch="$2"
    local git_dir
    git_dir=$(git -C "${worktree}" rev-parse --absolute-git-dir)
    local bisect_branch
    bisect_branch=$(cat "${git_dir}/BISECT_START" 2>/dev/null || true)
    if [[ -f "${git_dir}/BISECT_LOG" && "${bisect_branch#refs/heads/}" == "${branch}" ]]; then
        printf 'bisect\n'
        return 0
    fi
    local operation=""
    local operation_branch
    operation_branch=$(git -C "${worktree}" branch --show-current)

    if [[ -d "${git_dir}/rebase-merge" ]]; then
        operation="rebase"
        operation_branch=$(cat "${git_dir}/rebase-merge/head-name" 2>/dev/null || true)
    elif [[ -f "${git_dir}/rebase-apply/head-name" ]]; then
        operation="rebase"
        operation_branch=$(cat "${git_dir}/rebase-apply/head-name")
    elif [[ -d "${git_dir}/rebase-apply" ]]; then
        operation="patch series (git am)"
    elif [[ -f "${git_dir}/MERGE_HEAD" ]]; then
        operation="merge"
    elif git -C "${worktree}" rev-parse --verify --quiet CHERRY_PICK_HEAD >/dev/null; then
        operation="cherry-pick"
    elif git -C "${worktree}" rev-parse --verify --quiet REVERT_HEAD >/dev/null; then
        operation="revert"
    elif [[ -d "${git_dir}/sequencer" ]]; then
        operation="cherry-pick or revert"
    fi

    operation_branch="${operation_branch#refs/heads/}"
    if [[ -n "${operation}" && "${operation_branch}" == "${branch}" ]]; then
        printf '%s\n' "${operation}"
    fi
}

# Absolute path of the scratch worktree for <temp branch>. It sits beside the
# common git dir, so it never lands inside the caller's working tree, and only
# optimize creates anything there.
#
# Args: $1 = temp branch name.
scratch_worktree_path() {
    local temp_branch="$1"
    local common_dir
    common_dir=$(git rev-parse --path-format=absolute --git-common-dir)
    printf '%s/optimize-worktrees/%s\n' "${common_dir}" "${temp_branch}"
}

# Succeeds when <temp branch> is optimize's own scratch branch: the branch is
# checked out in the scratch worktree, where only optimize puts one. A branch
# with the same name that is anywhere else is the user's, and is never deleted.
#
# Args: $1 = temp branch name, $2 = scratch worktree path.
scratch_branch_is_own() {
    local temp_branch="$1"
    local worktree_dir="$2"
    local holding_worktree
    holding_worktree=$(worktree_holding_branch "${temp_branch}")
    [[ -n "${holding_worktree}" ]] || return 1
    [[ "${holding_worktree}" == "${worktree_dir}" || "${holding_worktree}" -ef "${worktree_dir}" ]]
}

# Succeeds when a branch named <temp branch> exists that optimize did not
# create. The run stops on it instead of deleting it.
#
# Args: $1 = temp branch name, $2 = scratch worktree path.
scratch_name_is_taken() {
    local temp_branch="$1"
    local worktree_dir="$2"
    git show-ref --verify --quiet "refs/heads/${temp_branch}" || return 1
    ! scratch_branch_is_own "${temp_branch}" "${worktree_dir}"
}

# Say on stderr that the scratch name is taken and what to do about it.
#
# Args: $1 = message prefix, $2 = temp branch name.
report_scratch_name_taken() {
    local prefix="$1"
    local temp_branch="$2"
    echo "${prefix}: a branch named '${temp_branch}' exists and is not checked out in optimize's scratch worktree, so it is left as it is." >&2
    echo "optimize needs that name for its scratch branch. Rename the branch with 'git branch -m ${temp_branch} <new-name>', or delete it with 'git branch -D ${temp_branch}' if it is a leftover of an earlier run that you do not need, then run optimize again. Nothing was changed." >&2
}

# Reclaim a leftover scratch worktree + temp branch from a PRIOR optimize run
# that failed/aborted/timed out before cleanup ran. The scratch worktree and
# the `<source>-optimize` branch that is checked out in it are throwaways — a
# stale leftover is always safe to discard. Without this a failed run
# permanently bricks every subsequent run at create-side-branch ("branch
# already exists"), masked as subprocess_died. The branch is deleted only when
# it is optimize's own (see scratch_branch_is_own), which is decided before
# the worktree that proves it is removed.
# Idempotent: a no-op when nothing is left over.
#
# Args: $1 = temp branch name, $2 = scratch worktree path.
reclaim_scratch_artifacts() {
    local temp_branch="$1"
    local worktree_dir="$2"
    local branch_is_own="false"
    if scratch_branch_is_own "${temp_branch}" "${worktree_dir}"; then
        branch_is_own="true"
    fi

    # Drop the registered worktree (handles the case where the source branch is
    # still checked out there, which would otherwise block the branch delete).
    if git worktree list --porcelain | grep -qxF "worktree ${worktree_dir}"; then
        git worktree remove --force "${worktree_dir}" >&2 || true
    fi
    # Clear any administrative entry for a worktree whose directory vanished
    # out-of-band, then remove a stale directory left on disk.
    git worktree prune >&2 || true
    if [[ -e "${worktree_dir}" ]]; then
        rm -rf "${worktree_dir}" >&2 || true
    fi
    # Finally drop the leftover branch itself.
    if [[ "${branch_is_own}" == "true" ]] && git show-ref --verify --quiet "refs/heads/${temp_branch}"; then
        git branch -D "${temp_branch}" >&2 || true
    fi
}
