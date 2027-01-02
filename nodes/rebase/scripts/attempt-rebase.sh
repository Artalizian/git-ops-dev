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

set -uo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd) || exit 1
# shellcheck source=_rebase-common.sh
source "${SCRIPT_DIR}/_rebase-common.sh" || exit 1

# The checkout that holds the branch: the workspace, or a linked worktree inside it.
RUN_DIRECTORY="${ARTALIZED_INPUT_directory}"
cd "${RUN_DIRECTORY}" || exit 1
TARGET_BRANCH="${ARTALIZED_INPUT_target_branch}"

STATE_FILE=$(rebase_state_file "${RUN_DIRECTORY}")
if [ ! -f "${STATE_FILE}" ]; then
    echo "ERROR: state file not found at '${STATE_FILE}'. check-preconditions.sh must run first." >&2
    exit 1
fi
# shellcheck disable=SC1090
source "${STATE_FILE}" || exit 1
record_is_of_this_run "${RUN_DIRECTORY}" || exit 1
SOURCE_BRANCH="${REBASE_SOURCE_BRANCH}"
TEMP_BRANCH="${REBASE_TEMP_BRANCH}"

# The way back to the start. Every refusal below names `git branch -d` and not
# `-D`: git then refuses to delete a temp branch that holds a commit of the
# caller's. It judges that against what is checked out, so go back first.
print_way_back() {
    echo "Your files and '${SOURCE_BRANCH}' are unchanged. To run rebase again, first go back with:" >&2
    echo "  git checkout ${SOURCE_BRANCH}" >&2
    echo "  git branch -d ${TEMP_BRANCH}" >&2
}

# Look at the checkout again, under the conditions of the first step. A rebase
# that cannot start would be reported as a conflict and handed to the agent,
# and the `git rebase --abort` below would abort a rebase of the caller's.
OPERATION=$(operation_in_progress "${RUN_DIRECTORY}")
if [ -n "${OPERATION}" ]; then
    echo "ERROR: a ${OPERATION} is in progress in '${RUN_DIRECTORY}', so the rebase was not started." >&2
    echo "Your files and '${SOURCE_BRANCH}' are unchanged. Finish or abort it, go back with 'git checkout ${SOURCE_BRANCH}', delete '${TEMP_BRANCH}' with 'git branch -d ${TEMP_BRANCH}', then run rebase again." >&2
    exit 1
fi
if [ "$(git branch --show-current)" != "${TEMP_BRANCH}" ]; then
    echo "ERROR: '${RUN_DIRECTORY}' is on $(checked_out_description "${RUN_DIRECTORY}") and no longer on '${TEMP_BRANCH}', so the rebase was not started." >&2
    echo "Your files and '${SOURCE_BRANCH}' are unchanged. Go back with 'git checkout ${SOURCE_BRANCH}', delete '${TEMP_BRANCH}' with 'git branch -d ${TEMP_BRANCH}', then run rebase again." >&2
    exit 1
fi
if [ -n "$(git status --porcelain)" ]; then
    echo "ERROR: '${RUN_DIRECTORY}' has uncommitted changes or untracked files that were not there when the run started, so the rebase was not started." >&2
    print_way_back
    echo "Then commit or stash the changes." >&2
    exit 1
fi

# An ignored file does not show in the status above, and git overwrites it
# where the target or a commit that is replayed has a file. The first step
# looked; this looks again for a file that was made since. A target that is
# gone by now is left to git, which says so below.
TARGET_COMMITS="refs/remotes/origin/${TARGET_BRANCH}"
if git rev-parse --verify --quiet "${TARGET_COMMITS}^{commit}" >/dev/null \
    && ! python3 "${SCRIPT_DIR}/files-in-the-way.py" "${TARGET_COMMITS}" "${REBASE_SOURCE_TIP}"; then
    print_way_back
    exit 1
fi

# Run the rebase non-interactively. GIT_EDITOR=true prevents any editor prompt.
# With rebase.updateRefs in the user's config, git would move the source branch
# and other branches along; only the apply step may move the source branch.
# With rerere.autoUpdate, git would stage a remembered resolution, and the conflict would leave no unmerged file.
REBASE_OUTPUT=$(GIT_EDITOR=true git -c rebase.updateRefs=false -c rerere.autoUpdate=false rebase "origin/${TARGET_BRANCH}" 2>&1)
REBASE_EXIT_CODE=$?
if [ "${REBASE_EXIT_CODE}" -eq 0 ]; then
    # What git rebased by itself needs no second look at the apply step: a
    # commit that is not on the copy was left out by git, not by an agent.
    printf 'REBASE_CLEAN_TIP=%q\n' "$(git rev-parse HEAD)" >>"${STATE_FILE}"
    echo '{"status": "clean"}'
    exit 0
fi

# Git fails for more than a conflict: a target that does not exist, no
# committer identity, a hook that refuses, a lock that is held. Only a rebase
# that git stopped in the middle with unmerged files is a conflict, and only
# that goes to the agent. Look before the abort, which clears both signs.
STOPPED_IN=$(operation_in_progress "${RUN_DIRECTORY}")
UNMERGED=$(git diff --name-only --diff-filter=U)

print_what_git_said() {
    echo "Git said:" >&2
    # Git ends its progress lines with a carriage return.
    tr '\r' '\n' <<<"${REBASE_OUTPUT}" | sed 's/^/  /' >&2
}

if [ "${STOPPED_IN}" = "rebase" ]; then
    # `git rebase --abort` resets the tracked files, so a change that the caller
    # made while the rebase ran would go with it. Git leaves only conflicted
    # files unstaged; any other such file is the caller's. A change that the
    # caller has staged cannot be told apart and is not seen here.
    CHANGED_BY_CALLER=$(comm -23 \
        <(git diff --name-only --ignore-submodules=all | sort -u) \
        <(sort -u <<<"${UNMERGED}"))
    if [ -n "${CHANGED_BY_CALLER}" ]; then
        echo "ERROR: git rebase stopped, and files without a conflict have changes in '${RUN_DIRECTORY}':" >&2
        sed 's/^/  /' <<<"${CHANGED_BY_CALLER}" >&2
        if [ -z "${UNMERGED}" ]; then
            print_what_git_said
        fi
        echo "The rebase was not aborted, because aborting it discards these changes. Copy them elsewhere, then run:" >&2
        echo "  git rebase --abort" >&2
        echo "  git checkout ${SOURCE_BRANCH}" >&2
        echo "  git branch -d ${TEMP_BRANCH}" >&2
        echo "Then run rebase again." >&2
        exit 1
    fi
    ABORT_OUTPUT=$(git rebase --abort 2>&1) || true
fi
STILL_OPEN=$(operation_in_progress "${RUN_DIRECTORY}")

if [ "${STOPPED_IN}" = "rebase" ] && [ -n "${UNMERGED}" ] && [ -z "${STILL_OPEN}" ]; then
    echo '{"status": "conflicts"}'
    exit 0
fi

if [ -z "${UNMERGED}" ]; then
    echo "ERROR: git rebase failed, and not on a conflict, so the rebase was not done and not handed to the agent." >&2
    print_what_git_said
else
    echo "ERROR: git rebase stopped on a conflict, and the attempt could not be aborted, so the rebase was not handed to the agent." >&2
fi
if [ -n "${STILL_OPEN}" ]; then
    echo "The rebase that this run started is still open, because git could not abort it:" >&2
    sed 's/^/  /' <<<"${ABORT_OUTPUT}" >&2
    echo "'${SOURCE_BRANCH}' is unchanged. Once the reason git gives is resolved, go back with:" >&2
    echo "  git rebase --abort" >&2
    echo "  git checkout ${SOURCE_BRANCH}" >&2
    echo "  git branch -d ${TEMP_BRANCH}" >&2
    echo "Then run rebase again." >&2
    echo "If 'git rebase --abort' still fails then, because the rebase was left half made (as on a full disk), 'git rebase --quit' removes it." >&2
else
    print_way_back
    echo "Resolve what git reports before you run rebase again." >&2
fi
exit 1
