#!/usr/bin/env bash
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
# Pipeline node: check-preconditions.
#
# Covers everything before the staging, deterministically and without any human
# prompt:
#   - detects an in-progress interactive rebase (push is skipped later when set)
#   - accepts an optional trigger-time target-branch input: when supplied and
#     different from the current checkout, switches to it BEFORE the mainline
#     guard evaluates the checkout, so an explicit request to target the
#     protected mainline branch is still guarded rather than bypassed. CLI
#     invocation needs no equivalent knob — the shell's cwd/worktree already
#     disambiguates the branch — so this only matters for UI-triggered runs,
#     which have no other way to select a target branch.
#   - detects the current branch and applies the DETERMINISTIC mainline guard:
#     when the checkout is the protected mainline branch the guard routes by
#     .artalized/config.json `mainline_commit_guard_fallback` to detach HEAD
#     (`detach`, the default) or create a fresh work branch (`create-branch`), so
#     a commit never lands on mainline unless the repository asks for it (`allow`)
#   - detects pre-staged files and selects the staging strategy
#     (`pre-staged` when something is already staged, else `stage-all`)
#   - accepts an optional trigger-time commit-message wording input, persisting
#     it for the agent node
#   - ends the pipeline cleanly as a no-op when there is nothing to commit
#
# Stdin: JSON map {"message": "<optional wording>",
#                  "target_branch": "<optional branch name>"} — the pipeline's
#        external `inputs:`, supplied by the caller at trigger time.
# Stdout: the routing token on its own last line — one of:
#         `has-changes` (proceed to stage/plan/commit) or `no-changes` (no-op).
# Side effects: writes run state to the shared commit.state file. When
#         `target_branch` is supplied it switches the caller's checkout to that
#         branch. When the mainline guard fires with `create-branch` it creates
#         and checks out a work branch; with `detach` it detaches HEAD. Both
#         keep the commit off mainline.

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=_commit-common.sh
source "${SCRIPT_DIR}/_commit-common.sh"

usage() {
    cat <<'EOF' >&2
Usage: check-preconditions.sh

Reads a JSON map on stdin with optional `message` and `target_branch` fields
and verifies all preconditions for the commit pipeline: rebase detection,
an optional switch to the requested target branch, deterministic mainline
guard, pre-staged detection, staging-strategy selection, and a clean no-op when
there is nothing to commit. Prints `has-changes` or `no-changes` as the last
stdout line. Exits non-zero on an unrecoverable error.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    usage
    exit 0
fi

# Print the ref of the branch <name> on a remote: on the one that
# `checkout.defaultRemote` names, then on origin, otherwise on the only remote
# that has it. Prints nothing when no remote or several others do.
# Args: $1 = the branch name.
remote_branch_ref() {
    local name="$1"
    local reference
    local found=()
    local remote
    for remote in "$(git config checkout.defaultRemote || true)" origin; do
        reference="refs/remotes/${remote}/${name}"
        if [[ -n "${remote}" ]] && git show-ref --verify --quiet "${reference}"; then
            printf '%s\n' "${reference}"
            return 0
        fi
    done
    while IFS= read -r remote; do
        reference="refs/remotes/${remote}/${name}"
        if git show-ref --verify --quiet "${reference}"; then
            found+=("${reference}")
        fi
    done < <(git remote)
    if [[ ${#found[@]} -eq 1 ]]; then
        printf '%s\n' "${found[0]}"
    fi
}

# Git runs the `post-checkout` hook after it has switched, and reports a failure
# of the hook as a failure of the switch. Say where the checkout is, and stop.
# Args: $1 = what the checkout is on now, $2 = what a new run does,
#       $3 = the commands that go back, or nothing when no command does.
stop_after_a_switch_that_was_done() {
    local way_back=""
    if [[ -n "$3" ]]; then
        way_back=", or go back with $3"
    fi
    echo "ERROR: the checkout is now on $1, but git reported a failure after the switch; its message is above. A post-checkout hook that fails does that. Your uncommitted changes are still there and nothing was committed. Run commit again $2${way_back}." >&2
    exit 1
}

INPUT=$(cat || true)

MESSAGE=$(printf '%s' "${INPUT}" | python3 -c '
import json, sys
raw = sys.stdin.read()
message = ""
if raw.strip():
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            message = (data.get("message") or "").strip()
    except (json.JSONDecodeError, ValueError):
        message = ""
print(message)
' 2>/dev/null || true)

TARGET_BRANCH_INPUT=$(printf '%s' "${INPUT}" | python3 -c '
import json, sys
raw = sys.stdin.read()
target_branch = ""
if raw.strip():
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            target_branch = (data.get("target_branch") or "").strip()
    except (json.JSONDecodeError, ValueError):
        target_branch = ""
print(target_branch)
' 2>/dev/null || true)

# `HEAD` is what git calls the branch of a checkout that is on none.
if [[ "${TARGET_BRANCH_INPUT}" == "HEAD" ]]; then
    TARGET_BRANCH_INPUT=""
fi

# A caller that lists branches with git's short names gives `heads/<name>` for
# a branch that shares its name with a tag.
if [[ -n "${TARGET_BRANCH_INPUT}" ]]; then
    NAMED_BRANCH=$(python3 "${SCRIPT_DIR}/../../../scripts/local_branch.py" "${TARGET_BRANCH_INPUT}")
    TARGET_BRANCH_INPUT="${NAMED_BRANCH:-${TARGET_BRANCH_INPUT}}"
fi

# Rebase / detached-HEAD detection — both suppress the push step later.
REBASE_IN_PROGRESS=$(rebase_in_progress)
if [[ -z "${REBASE_IN_PROGRESS}" ]]; then
    REBASE_IN_PROGRESS=0
fi

# Resolve the protected mainline branch and the current checkout.
MAINLINE_BRANCH=$(python3 "${SCRIPT_DIR}/../../../scripts/mainline.py")
CURRENT_BRANCH=$(git branch --show-current || true)

# Optional trigger-time target branch: switch the caller's checkout
# to it BEFORE the mainline guard evaluates CURRENT_BRANCH, so an explicit
# request to target the protected mainline branch is still guarded rather than
# landing there directly.
if [[ -n "${TARGET_BRANCH_INPUT}" && "${TARGET_BRANCH_INPUT}" != "${CURRENT_BRANCH}" ]]; then
    if [[ "${REBASE_IN_PROGRESS}" -eq 1 ]]; then
        echo "ERROR: cannot switch to target branch '${TARGET_BRANCH_INPUT}' while a rebase is in progress." >&2
        exit 1
    fi
    # `-` is the previous branch to git, and any other such name an option.
    if [[ "${TARGET_BRANCH_INPUT}" == -* ]]; then
        echo "ERROR: '${TARGET_BRANCH_INPUT}' is not a branch name. Nothing was changed." >&2
        exit 1
    fi
    # The ref is settled here, so that the check below and the switch are about
    # the same one. `git switch` takes a branch only: `git checkout` would leave
    # the checkout on no branch for a tag or a commit.
    TARGET_REF="refs/heads/${TARGET_BRANCH_INPUT}"
    CREATE_BRANCH=0
    if ! git show-ref --verify --quiet "${TARGET_REF}"; then
        TARGET_REF=$(remote_branch_ref "${TARGET_BRANCH_INPUT}")
        CREATE_BRANCH=1
    fi
    if [[ -z "${TARGET_REF}" ]]; then
        echo "ERROR: could not switch to target branch '${TARGET_BRANCH_INPUT}'. It has to be a branch that exists locally or on a remote: the remote that checkout.defaultRemote names, then origin, otherwise the only remote that has it. Nothing was changed." >&2
        exit 1
    fi
    # Git overwrites an ignored file that is in the place of a file of the
    # target, and deletes what only the folder of a submodule holds.
    if ! python3 "${SCRIPT_DIR}/../../../scripts/files_in_the_way.py" "${TARGET_REF}"; then
        exit 1
    fi
    # The branch is made before any file is written: `git switch --create` writes
    # the files first, and stops halfway when it then cannot create the branch.
    SWITCH_REFUSED="ERROR: could not switch to target branch '${TARGET_BRANCH_INPUT}'; git's message above says why. Nothing was changed."
    if [[ "${CREATE_BRANCH}" -eq 1 ]] && ! git branch --track "${TARGET_BRANCH_INPUT}" "${TARGET_REF}" >&2; then
        echo "${SWITCH_REFUSED}" >&2
        exit 1
    fi
    # A branch without a commit is gone once the checkout has left it.
    WAY_BACK=""
    if [[ -n "${CURRENT_BRANCH}" ]] && git rev-parse --verify --quiet HEAD >/dev/null; then
        WAY_BACK="'git switch ${CURRENT_BRANCH}'"
    elif [[ -z "${CURRENT_BRANCH}" ]]; then
        WAY_BACK="'git switch --detach $(git rev-parse --short HEAD)'"
    fi
    if ! git switch "${TARGET_BRANCH_INPUT}" >&2; then
        if [[ "$(git branch --show-current)" == "${TARGET_BRANCH_INPUT}" ]]; then
            NOW_ON="'${TARGET_BRANCH_INPUT}'"
            if [[ "${CREATE_BRANCH}" -eq 1 ]]; then
                NOW_ON+=", which the run created from '${TARGET_REF#refs/remotes/}'"
                WAY_BACK+="${WAY_BACK:+ and 'git branch -d ${TARGET_BRANCH_INPUT}'}"
            fi
            NEXT_RUN="to commit on '${TARGET_BRANCH_INPUT}'"
            # The next run does not commit on the main branch, it leaves it.
            if [[ "${TARGET_BRANCH_INPUT}" == "${MAINLINE_BRANCH}" && "$(read_config_value "mainline_commit_guard_fallback" "detach")" != "allow" ]]; then
                NEXT_RUN="to go on, which keeps the commit off '${MAINLINE_BRANCH}'"
            fi
            stop_after_a_switch_that_was_done "${NOW_ON}" "${NEXT_RUN}" "${WAY_BACK}"
        fi
        if [[ "${CREATE_BRANCH}" -eq 1 ]]; then
            git branch -D "${TARGET_BRANCH_INPUT}" >&2
        fi
        echo "${SWITCH_REFUSED}" >&2
        exit 1
    fi
    CURRENT_BRANCH="${TARGET_BRANCH_INPUT}"
fi

# Deterministic mainline guard: a commit must never land on the protected
# mainline branch without human input being required. When the caller is on
# mainline we route by config instead of prompting.
# The first commit of a repository has nothing to protect and nothing to detach from.
GUARD_ACTION="none"
if git rev-parse --verify --quiet HEAD >/dev/null && [[ "${REBASE_IN_PROGRESS}" -eq 0 && -n "${CURRENT_BRANCH}" && "${CURRENT_BRANCH}" == "${MAINLINE_BRANCH}" ]]; then
    FALLBACK=$(read_config_value "mainline_commit_guard_fallback" "detach")
    case "${FALLBACK}" in
        create-branch|create_branch)
            WORK_BRANCH="work/commit-$(date +%Y%m%d-%H%M%S)"
            if ! git checkout -b "${WORK_BRANCH}" >&2; then
                if [[ "$(git branch --show-current)" == "${WORK_BRANCH}" ]]; then
                    stop_after_a_switch_that_was_done "the new branch '${WORK_BRANCH}', which the run created to keep the commit off '${MAINLINE_BRANCH}'" "to commit on '${WORK_BRANCH}'" "'git switch ${MAINLINE_BRANCH}' and 'git branch -d ${WORK_BRANCH}'"
                fi
                echo "ERROR: could not create the branch '${WORK_BRANCH}' to keep the commit off '${MAINLINE_BRANCH}'; git's message above says why. The checkout is still on '${MAINLINE_BRANCH}'." >&2
                exit 1
            fi
            GUARD_ACTION="create-branch:${WORK_BRANCH}"
            CURRENT_BRANCH="${WORK_BRANCH}"
            echo "Mainline guard: was on protected '${MAINLINE_BRANCH}', created and switched to '${WORK_BRANCH}'." >&2
            ;;
        allow)
            echo "Mainline guard: committing on '${MAINLINE_BRANCH}', which .artalized/config.json allows." >&2
            ;;
        detach|*)
            if ! git checkout --detach >&2; then
                if [[ -z "$(git branch --show-current)" ]]; then
                    stop_after_a_switch_that_was_done "no branch, which keeps the commit off '${MAINLINE_BRANCH}'" "to commit there" "'git switch ${MAINLINE_BRANCH}'"
                fi
                echo "ERROR: could not leave '${MAINLINE_BRANCH}' to keep the commit off it; git's message above says why. The checkout is still on '${MAINLINE_BRANCH}'." >&2
                exit 1
            fi
            GUARD_ACTION="detach"
            CURRENT_BRANCH=""
            echo "Mainline guard: was on protected '${MAINLINE_BRANCH}', detached HEAD so the commit does not land on mainline." >&2
            ;;
    esac
fi

HEAD_DETACHED=$(head_detached)

# Pre-staged detection drives the staging strategy: honour a caller who staged a
# specific subset (pre-staged), otherwise stage everything (stage-all).
if git diff --cached --quiet; then
    STAGED_PRESENT=0
    STAGING_STRATEGY="stage-all"
else
    STAGED_PRESENT=1
    STAGING_STRATEGY="pre-staged"
fi

# Determine whether there is anything to commit at all. With pre-staged files
# the scope is exactly the staged set; otherwise the scope is any modified or
# untracked file in the working tree.
if [[ "${STAGED_PRESENT}" -eq 1 ]]; then
    HAS_CHANGES=1
elif [[ -n "$(git status --porcelain)" ]]; then
    HAS_CHANGES=1
else
    HAS_CHANGES=0
fi

STATE_FILE=$(commit_state_file)
# Branch names are written with %q: the later nodes `source` this file.
{
    printf 'MAINLINE_BRANCH=%q\n' "${MAINLINE_BRANCH}"
    printf 'CURRENT_BRANCH=%q\n' "${CURRENT_BRANCH}"
    printf 'GUARD_ACTION=%s\n' "${GUARD_ACTION}"
    printf 'REBASE_IN_PROGRESS=%s\n' "${REBASE_IN_PROGRESS}"
    printf 'HEAD_DETACHED=%s\n' "${HEAD_DETACHED}"
    printf 'STAGED_PRESENT=%s\n' "${STAGED_PRESENT}"
    printf 'STAGING_STRATEGY=%s\n' "${STAGING_STRATEGY}"
    printf 'HAS_CHANGES=%s\n' "${HAS_CHANGES}"
    # The user-supplied wording may contain spaces, quotes, or newlines, so it is
    # persisted %q-quoted — safe to re-source with `source "${STATE_FILE}"`.
    printf 'USER_MESSAGE=%q\n' "${MESSAGE}"
} >"${STATE_FILE}"

if [[ "${HAS_CHANGES}" -eq 0 ]]; then
    echo "No changes to commit — the pipeline ends cleanly as a no-op." >&2
    echo "no-changes"
    exit 0
fi

echo "Preconditions satisfied: branch='${CURRENT_BRANCH:-<detached>}', strategy='${STAGING_STRATEGY}', rebase=${REBASE_IN_PROGRESS}, detached=${HEAD_DETACHED}." >&2
echo "has-changes"
