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

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=_rebase-common.sh
source "${SCRIPT_DIR}/_rebase-common.sh"

# The checkout that holds the branch: the workspace, or a linked worktree inside it.
RUN_DIRECTORY="${ARTALIZED_INPUT_directory}"
cd "${RUN_DIRECTORY}"

STATE_FILE=$(rebase_state_file "${RUN_DIRECTORY}")
if [ ! -f "${STATE_FILE}" ]; then
    echo "ERROR: state file not found at '${STATE_FILE}'. check-preconditions.sh must run first." >&2
    exit 1
fi
# shellcheck disable=SC1090
source "${STATE_FILE}"
if ! record_is_of_this_run "${RUN_DIRECTORY}"; then
    exit 1
fi
SOURCE_BRANCH="${REBASE_SOURCE_BRANCH}"
SOURCE_TIP="${REBASE_SOURCE_TIP}"
TEMP_BRANCH="${REBASE_TEMP_BRANCH}"
TARGET_BRANCH="${REBASE_TARGET_BRANCH}"
TARGET_TIP="${REBASE_TARGET_TIP}"

# Said before every `git branch -D` below: the rebased commits are unmerged, so
# `-d` would refuse, and `-D` also takes what the caller committed on the branch.
DELETE_WARNING="Commits you made on '${TEMP_BRANCH}' are deleted with it; copy them to another branch first."

# Look at the checkout as it is NOW, not as the first step found it: an agent
# and other steps ran since, and the caller may have worked in it. Each
# refusal below leaves every branch and every file as it is.
OPERATION=$(operation_in_progress "${RUN_DIRECTORY}")
if [ -n "${OPERATION}" ]; then
    echo "ERROR: a ${OPERATION} is in progress in '${RUN_DIRECTORY}', so the rebase was not applied." >&2
    if [ "${OPERATION}" = "rebase" ]; then
        echo "Aborting a rebase discards uncommitted changes to tracked files; copy them elsewhere first." >&2
    fi
    echo "Your files and '${SOURCE_BRANCH}' are unchanged. Finish or abort it. ${DELETE_WARNING} To run rebase again, first go back with 'git checkout ${SOURCE_BRANCH}' and 'git branch -D ${TEMP_BRANCH}'." >&2
    exit 1
fi
if [ "$(git branch --show-current)" != "${TEMP_BRANCH}" ]; then
    echo "ERROR: '${RUN_DIRECTORY}' is on $(checked_out_description "${RUN_DIRECTORY}") and no longer on '${TEMP_BRANCH}', so the rebase was not applied." >&2
    echo "Your files and '${SOURCE_BRANCH}' are unchanged. The rebased commits are on '${TEMP_BRANCH}'. ${DELETE_WARNING} To run rebase again, first delete it with 'git branch -D ${TEMP_BRANCH}'." >&2
    exit 1
fi
if ! git show-ref --verify --quiet "refs/heads/${SOURCE_BRANCH}"; then
    echo "ERROR: branch '${SOURCE_BRANCH}' no longer exists, so the rebase was not applied. The rebased commits are on '${TEMP_BRANCH}'." >&2
    echo "If you renamed it, go back with 'git checkout <its new name>'. To bring it back as it was, run 'git checkout -b ${SOURCE_BRANCH} ${SOURCE_TIP}'." >&2
    echo "${DELETE_WARNING} Then, before you run rebase again, delete it with 'git branch -D ${TEMP_BRANCH}'." >&2
    exit 1
fi
# A branch that is checked out somewhere must not be moved under that checkout.
OPEN_IN=$(git worktree list --porcelain | awk -v ref="branch refs/heads/${SOURCE_BRANCH}" '
    /^worktree / { directory = substr($0, 10) }
    $0 == ref { print directory; exit }
')
if [ -n "${OPEN_IN}" ]; then
    echo "ERROR: '${SOURCE_BRANCH}' is now checked out in '${OPEN_IN}', so the rebase was not applied." >&2
    echo "Your files and '${SOURCE_BRANCH}' are unchanged. The rebased commits are on '${TEMP_BRANCH}'. ${DELETE_WARNING} To run rebase again, first switch this checkout to another branch, or close the other worktree and run 'git checkout ${SOURCE_BRANCH}'. Then delete '${TEMP_BRANCH}' with 'git branch -D ${TEMP_BRANCH}'." >&2
    exit 1
fi
# The rebase was built from SOURCE_TIP. A branch that has moved since then
# holds commits the rebase does not have, so applying it would drop them.
CURRENT_TIP=$(git rev-parse "refs/heads/${SOURCE_BRANCH}^{commit}")
if [ "${CURRENT_TIP}" != "${SOURCE_TIP}" ]; then
    echo "ERROR: '${SOURCE_BRANCH}' moved while rebase ran (it was at ${SOURCE_TIP}, it is now at ${CURRENT_TIP}), so the rebase was not applied." >&2
    echo "Your files and '${SOURCE_BRANCH}' are unchanged. ${DELETE_WARNING} To run rebase again, first go back with 'git checkout ${SOURCE_BRANCH}' and 'git branch -D ${TEMP_BRANCH}'." >&2
    exit 1
fi

# A rebase that happened left the copy on top of the target. When the agent
# gave up and aborted, the copy is where the run made it, and moving the
# branch to it and pushing would report a rebase that did not happen. The
# target is judged by the commit the first step saw, so that a later fetch that
# adds commits does not fail a good rebase. A target that was rewritten and
# fetched during the run does fail it, also after a rebase onto the new one.
REBASED_TIP=$(git rev-parse HEAD)
if ! git merge-base --is-ancestor "${TARGET_TIP}" "${REBASED_TIP}"; then
    echo "ERROR: '${SOURCE_BRANCH}' was not rebased: '${TEMP_BRANCH}' is not on top of 'origin/${TARGET_BRANCH}' (${TARGET_TIP}). Nothing was applied and nothing is pushed." >&2
    if ! git merge-base --is-ancestor "${TARGET_TIP}" "origin/${TARGET_BRANCH}" 2>/dev/null; then
        echo "'origin/${TARGET_BRANCH}' no longer contains that commit: it was rewritten while the run worked, so a rebase onto the new target fails this check too." >&2
    fi
    # `git branch -d` deletes the copy only when it has no commit of its own.
    if [ "${REBASED_TIP}" = "${SOURCE_TIP}" ]; then
        echo "'${TEMP_BRANCH}' holds the same commits as '${SOURCE_BRANCH}': the rebase was given up. When conflicts were being resolved, the report of that step names the files." >&2
        echo "Your files and '${SOURCE_BRANCH}' are unchanged. To run rebase again, first go back with 'git checkout ${SOURCE_BRANCH}' and 'git branch -d ${TEMP_BRANCH}'." >&2
    else
        echo "Your files and '${SOURCE_BRANCH}' are unchanged. ${DELETE_WARNING} To run rebase again, first go back with 'git checkout ${SOURCE_BRANCH}' and 'git branch -D ${TEMP_BRANCH}'." >&2
    fi
    exit 1
fi

# On top of the target is not yet rebased. An agent that resolved conflicts
# can have merged the target in, which keeps the old commits below the merge,
# or can have skipped commits, which drops their changes. A commit can be gone
# with nothing lost, as when the target holds its change or it was squashed into
# another, so it is refused only when git cannot show that. What git rebased by
# itself, and a branch that no commit changed, are not looked at.
LEFT_OUT=""
if [ "${REBASED_TIP}" != "${SOURCE_TIP}" ] && [ "${REBASED_TIP}" != "${REBASE_CLEAN_TIP:-}" ]; then
    # Each finding is a line `<kind><TAB><commit>`.
    if ! FINDINGS=$(python3 "${SCRIPT_DIR}/left-out-commits.py" "${TARGET_TIP}" "${SOURCE_TIP}" "${REBASED_TIP}" "refs/remotes/origin/${TARGET_BRANCH}"); then
        echo "ERROR: the commits of '${TEMP_BRANCH}' could not be compared with those of '${SOURCE_BRANCH}', so the rebase was not applied. Git's reason is above." >&2
        echo "Your files and '${SOURCE_BRANCH}' are unchanged. ${DELETE_WARNING} To run rebase again, first go back with 'git checkout ${SOURCE_BRANCH}' and 'git branch -D ${TEMP_BRANCH}'." >&2
        exit 1
    fi
    NOT_ON_TARGET=$(sed -n $'s/^not-on-target\t/  /p' <<<"${FINDINGS}")
    MISSING=$(sed -n $'s/^missing\t/  /p' <<<"${FINDINGS}")
    LEFT_OUT=$(sed -n $'s/^nothing-missing\t/  /p' <<<"${FINDINGS}")
    if [ -n "${NOT_ON_TARGET}" ]; then
        echo "ERROR: '${SOURCE_BRANCH}' was not rebased: '${TEMP_BRANCH}' contains 'origin/${TARGET_BRANCH}', but these of its commits are not on top of it. That is what merging the target in leaves. Nothing was applied and nothing is pushed." >&2
        echo "${NOT_ON_TARGET}" >&2
        echo "Your files and '${SOURCE_BRANCH}' are unchanged. ${DELETE_WARNING} To run rebase again, first go back with 'git checkout ${SOURCE_BRANCH}' and 'git branch -D ${TEMP_BRANCH}'." >&2
        exit 1
    fi
    if [ -n "${MISSING}" ]; then
        echo "ERROR: the rebase of '${SOURCE_BRANCH}' left out these of its commits, and git cannot show that 'origin/${TARGET_BRANCH}' already holds their changes. Nothing was applied and nothing is pushed." >&2
        echo "${MISSING}" >&2
        echo "A commit is also listed when its author, date or subject was changed." >&2
        if [ -n "${LEFT_OUT}" ]; then
            echo "These are also not on the rebased branch as commits of their own, but git shows that none of their changes is missing:" >&2
            echo "${LEFT_OUT}" >&2
        fi
        echo "Your files and '${SOURCE_BRANCH}' are unchanged, and the rebased commits are on '${TEMP_BRANCH}'. Whether the branch may go on without these commits is yours to decide. If it may, apply and push the rebase yourself:" >&2
        echo "  git branch -f ${SOURCE_BRANCH} refs/heads/${TEMP_BRANCH}" >&2
        echo "  git checkout ${SOURCE_BRANCH}" >&2
        echo "  git branch -d ${TEMP_BRANCH}" >&2
        echo "  git push --force-with-lease origin refs/heads/${SOURCE_BRANCH}" >&2
        echo "If it may not: ${DELETE_WARNING} Go back with 'git checkout ${SOURCE_BRANCH}' and 'git branch -D ${TEMP_BRANCH}', then run rebase again." >&2
        exit 1
    fi
fi

# Apply the rebased state to the working branch without writing a file. The
# checkout is on the temp branch, so its files and its index already are the
# rebased ones. Only the source branch has to move to the same commit, and the
# checkout has to be switched to it. Switching between two branches at one
# commit changes no file and no index entry, so whatever is not committed in
# this checkout, staged or not, stays exactly as it is.
# The third argument makes git refuse the move when the branch is no longer
# at SOURCE_TIP, so a commit made in this very moment is not lost.
if ! git update-ref -m "rebase: apply the rebased commits" "refs/heads/${SOURCE_BRANCH}" "${REBASED_TIP}" "${SOURCE_TIP}" >&2; then
    echo "ERROR: failed to move '${SOURCE_BRANCH}' to the rebased commits. Your files and '${SOURCE_BRANCH}' are unchanged." >&2
    exit 1
fi
# The exit code does not say whether the switch happened: git returns that of a
# failing post-checkout hook after it switched. So look at what is checked out.
git checkout "${SOURCE_BRANCH}" -- >&2 || true
if [ "$(git branch --show-current)" != "${SOURCE_BRANCH}" ]; then
    # Take the move back, again only if the branch is still where this step put it.
    if git update-ref -m "rebase: take the move back" "refs/heads/${SOURCE_BRANCH}" "${SOURCE_TIP}" "${REBASED_TIP}" >&2; then
        echo "ERROR: '${RUN_DIRECTORY}' could not be switched to '${SOURCE_BRANCH}', so the rebase was not applied. Git's reason is above." >&2
        echo "Your files and '${SOURCE_BRANCH}' are unchanged. The rebased commits are on '${TEMP_BRANCH}'." >&2
    else
        echo "ERROR: '${RUN_DIRECTORY}' could not be switched to '${SOURCE_BRANCH}', and the branch could not be moved back. Git's reasons are above." >&2
        echo "'${SOURCE_BRANCH}' is at the rebased commits. Before the rebase it was at ${SOURCE_TIP}." >&2
    fi
    echo "Once the reason git gives is resolved, go back with 'git checkout ${SOURCE_BRANCH}'. ${DELETE_WARNING} To run rebase again, then delete it with 'git branch -D ${TEMP_BRANCH}'." >&2
    exit 1
fi

# Clean up the temp branch and the record of this run.
git branch -D "${TEMP_BRANCH}" >&2
rm -f "${STATE_FILE}"

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "The uncommitted changes in '${RUN_DIRECTORY}' were kept as they are." >&2
fi
if [ -n "${LEFT_OUT}" ]; then
    echo "These commits of '${SOURCE_BRANCH}' are not on the rebased branch as commits of their own. Git shows that none of their changes is missing:" >&2
    echo "${LEFT_OUT}" >&2
fi
echo "'${SOURCE_BRANCH}' was at ${SOURCE_TIP} before the rebase." >&2
if [ "${REBASED_TIP}" = "${SOURCE_TIP}" ]; then
    echo "'${SOURCE_BRANCH}' was already on top of 'origin/${TARGET_BRANCH}', so no commit changed. Deleted '${TEMP_BRANCH}'."
else
    echo "Applied rebased state to '${SOURCE_BRANCH}' and deleted '${TEMP_BRANCH}'."
fi
