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

# Shared helpers for the rebase node scripts. Sourced, not executed. The
# rebase runs in the caller's own checkout, and other steps, an agent and
# sometimes an approval lie between the first step and the last. So every step
# looks at the checkout again before it acts, with what is defined here:
#   - the file in which the first step records what the run started from
#   - the id of the run, by which a step knows that record as its own
#   - the lock under which a step claims a checkout for its run
#   - detection of a git operation in progress in a working tree
#   - the name of what a working tree has checked out, for messages
#
# No `set -e` here; callers own their own shell options.

# Absolute path of the file that records the run for the working tree at
# <directory>. It sits in that working tree's own git directory, so a run in a
# linked worktree and a run in the main checkout do not share it.
#
# Args: $1 = working tree path.
rebase_state_file() {
    local directory="$1"
    local git_dir
    git_dir=$(git -C "${directory}" rev-parse --absolute-git-dir)
    printf '%s/artalized-rebase.state\n' "${git_dir}"
}

# Print the id of the run that this step belongs to, or nothing when the engine
# gave none. A run that continues a failed run has a run id of its own, but
# names the run it continues in ARTALIZED_RETRY_BUDGET_RUN_ID, so it finds the
# record of that run as its own.
rebase_run_id() {
    printf '%s\n' "${ARTALIZED_RETRY_BUDGET_RUN_ID:-${ARTALIZED_RUN_ID:-}}"
}

# Print the value that the state file <file> records under <name>, or nothing
# when it does not record one. The file may be anything, so it is not run: the
# value is taken from its line and the quoting of `printf %q` is undone.
#
# Args: $1 = state file, $2 = variable name.
recorded_value() {
    local state_file="$1"
    local name="$2"
    local value
    value=$(sed -n "s/^${name}=//p" "${state_file}" 2>/dev/null | tail -n 1) || value=""
    # %q writes $'...' for characters that the locale cannot print.
    if [[ "${value}" == \$\'*\' ]]; then
        value="${value:2:${#value}-3}"
        printf '%b\n' "${value//\\\'/\'}"
    else
        sed 's/\\\(.\)/\1/g' <<<"${value}"
    fi
}

# Succeed when the state file that the caller has sourced is the record of this
# run. Otherwise say why not and fail; the caller then stops. With two ids that
# differ, another run has written its own record over this run's, and this run
# would go on with that run's branch.
#
# Args: $1 = working tree path.
record_is_of_this_run() {
    local directory="$1"
    local run_id
    run_id=$(rebase_run_id)
    if [[ -z "${run_id}" ]]; then
        echo "ERROR: the engine provided no run id to this step, so it cannot tell whether the record in '${directory}' is its own. It stopped and changed nothing more." >&2
        return 1
    fi
    if [[ -z "${REBASE_RUN_ID:-}" ]]; then
        echo "ERROR: the record of the run in '${directory}' names no run id, so it may be incomplete and this step cannot tell whose it is. It stopped and changed nothing more." >&2
        echo "Run rebase again; its first step says what to clear, if anything." >&2
        return 1
    fi
    if [[ "${REBASE_RUN_ID}" != "${run_id}" ]]; then
        echo "ERROR: another rebase run, of '${REBASE_SOURCE_BRANCH:-}', started in '${directory}' after this run, so this run stopped and changed nothing more." >&2
        echo "Wait for that run to end, then run rebase again." >&2
        return 1
    fi
    # The first step writes all of these; a record that lacks one was cut off.
    local name
    for name in REBASE_SOURCE_BRANCH REBASE_SOURCE_TIP REBASE_TEMP_BRANCH REBASE_TARGET_BRANCH REBASE_TARGET_TIP; do
        if [[ -z "${!name:-}" ]]; then
            echo "ERROR: the record of the run in '${directory}' is incomplete: it has no ${name}. This step stopped and changed nothing more." >&2
            echo "Run rebase again; its first step says what to clear, if anything." >&2
            return 1
        fi
    done
    return 0
}

# How long a step waits, in seconds, for a step of another run that holds the
# lock. Such a step holds it for as long as a `git checkout` takes.
: "${REBASE_LOCK_WAIT_SECONDS:=10}"

# Take the lock of the repository that <directory> belongs to, and hold it
# until this step ends. The first step looks whether another run has a
# checkout or a copy and then claims both for its own run, and the second step
# makes the copy. Two runs that start together would each find nothing of the
# other, and both would go on. Under the lock, one of them sees what the other
# did. The kernel frees the lock when the step ends, however it ends.
#
# Args: $1 = working tree path.
take_rebase_lock() {
    local directory="$1"
    local lock_file
    lock_file="$(cd "${directory}" && cd "$(git rev-parse --git-common-dir)" && pwd -P)/artalized-rebase.lock" || return 1
    local taken=0
    # A failed `exec` ends the script before any message of ours, so the file is
    # opened in a subshell first.
    if (exec 9>>"${lock_file}"); then
        exec 9>>"${lock_file}"
        python3 -c '
import fcntl, sys, time
deadline = time.monotonic() + float(sys.argv[1])
while True:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(75)
        time.sleep(0.05)
' "${REBASE_LOCK_WAIT_SECONDS}" || taken=$?
    else
        taken=1
    fi
    if [[ "${taken}" -eq 0 ]]; then
        # A program that git starts and leaves running would keep the lock, so
        # give it back by name and do not count on the step's end alone.
        trap "python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_UN)' 2>/dev/null" EXIT
        return 0
    fi
    exec 9>&-
    if [[ "${taken}" -eq 75 ]]; then
        echo "ERROR: another rebase run is starting in this repository right now, and did not finish that within ${REBASE_LOCK_WAIT_SECONDS} seconds. This step changed nothing. Run rebase again." >&2
    else
        echo "ERROR: the lock '${lock_file}' could not be taken, so this step cannot tell whether another rebase run is starting. It changed nothing." >&2
    fi
    return 1
}

# Print the working tree that has <branch> checked out, or nothing.
#
# Args: $1 = branch name.
checked_out_in() {
    local branch="$1"
    git worktree list --porcelain | awk -v ref="branch refs/heads/${branch}" '
        /^worktree / { directory = substr($0, 10) }
        $0 == ref { print directory; exit }
    '
}

# Print the working tree in which a rebase of <branch> is in progress, or
# nothing. Git lists such a working tree as detached, so `checked_out_in` does
# not find it.
#
# Args: $1 = branch name.
being_rebased_in() {
    local branch="$1"
    local directory git_dir head_name
    while IFS= read -r directory; do
        git_dir=$(git -C "${directory}" rev-parse --absolute-git-dir 2>/dev/null) || continue
        for head_name in "${git_dir}/rebase-merge/head-name" "${git_dir}/rebase-apply/head-name"; do
            if [[ -f "${head_name}" && "$(<"${head_name}")" == "refs/heads/${branch}" ]]; then
                printf '%s\n' "${directory}"
                return 0
            fi
        done
    done < <(git worktree list --porcelain | sed -n 's/^worktree //p')
}

# Print the name of the git operation that is in progress in the working tree
# at <directory>, or nothing when there is none. The rebase switches branches
# in that working tree, which cancels a cherry-pick or a revert, and its own
# `git rebase --abort` would abort a rebase the caller had paused there.
#
# Args: $1 = working tree path.
operation_in_progress() {
    local directory="$1"
    local git_dir
    git_dir=$(git -C "${directory}" rev-parse --absolute-git-dir)
    local operation=""

    if [[ -d "${git_dir}/rebase-merge" ]]; then
        operation="rebase"
    elif [[ -f "${git_dir}/rebase-apply/applying" ]]; then
        operation="patch series (git am)"
    elif [[ -d "${git_dir}/rebase-apply" ]]; then
        operation="rebase"
    elif [[ -f "${git_dir}/MERGE_HEAD" ]]; then
        operation="merge"
    elif git -C "${directory}" rev-parse --verify --quiet CHERRY_PICK_HEAD >/dev/null; then
        operation="cherry-pick"
    elif git -C "${directory}" rev-parse --verify --quiet REVERT_HEAD >/dev/null; then
        operation="revert"
    elif [[ -d "${git_dir}/sequencer" ]]; then
        operation="cherry-pick or revert"
    elif [[ -f "${git_dir}/BISECT_LOG" ]]; then
        operation="bisect"
    fi

    if [[ -n "${operation}" ]]; then
        printf '%s\n' "${operation}"
    fi
}

# Print what the working tree at <directory> has checked out, for a message:
# the branch name in quotes, or "a detached HEAD".
#
# Args: $1 = working tree path.
checked_out_description() {
    local directory="$1"
    local branch
    branch=$(git -C "${directory}" branch --show-current)
    if [[ -n "${branch}" ]]; then
        printf "'%s'\n" "${branch}"
    else
        printf 'a detached HEAD\n'
    fi
}
