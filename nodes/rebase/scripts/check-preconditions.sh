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

# Stdin: JSON map {"source_branch": "<value-or-empty>",
#                  "target_branch": "<value-or-empty>"} produced by the engine
# from the pipeline's external `inputs:`, supplied by the caller at trigger
# time. `source_branch` selects which branch the run rebases; when omitted the
# current checkout is used. `target_branch` falls back to
# .artalized/config.json mainline_branch, then to the repository's own main
# branch (scripts/mainline.py).
INPUT=$(cat)

PARSED=$(printf '%s' "${INPUT}" | python3 -c '
import json, sys
raw = sys.stdin.read()
source = ""
target = ""
if raw.strip():
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            source = (data.get("source_branch") or "").strip()
            target = (data.get("target_branch") or "").strip()
        else:
            target = str(data).strip()
    except (json.JSONDecodeError, ValueError):
        target = raw.strip()
print(source)
print(target)
' 2>/dev/null)
SOURCE_FROM_INPUT=$(printf '%s\n' "${PARSED}" | sed -n '1p')
TARGET_FROM_INPUT=$(printf '%s\n' "${PARSED}" | sed -n '2p')

if [ -n "${TARGET_FROM_INPUT}" ]; then
    TARGET_BRANCH="${TARGET_FROM_INPUT}"
else
    TARGET_BRANCH=$(python3 "$(dirname "${BASH_SOURCE[0]}")/../../../scripts/mainline.py")
fi

# The later steps know the record of this run by the run's id.
RUN_ID=$(rebase_run_id)
if [ -z "${RUN_ID}" ]; then
    echo "PRECONDITION FAILED: the engine provided no run id, so this run could not tell its own record from another run's." >&2
    exit 1
fi

# Fetch latest remote state.
git remote update >&2

# The rebase goes onto the target as origin has it. The fetch keeps the
# reference of a branch that origin no longer has, so origin itself is asked.
# Exit code 2 says that it has no such branch.
ASKED_ORIGIN=0
git ls-remote --exit-code --heads origin "refs/heads/${TARGET_BRANCH}" >/dev/null || ASKED_ORIGIN=$?
if [ "${ASKED_ORIGIN}" -eq 2 ]; then
    echo "PRECONDITION FAILED: target branch '${TARGET_BRANCH}' does not exist on origin. Nothing was changed." >&2
    if git show-ref --verify --quiet "refs/heads/${TARGET_BRANCH}"; then
        echo "It exists in this repository only. Push it with 'git push origin refs/heads/${TARGET_BRANCH}', or name a target that origin has, then run rebase again." >&2
    else
        echo "Name a target that origin has, then run rebase again." >&2
    fi
    exit 1
elif [ "${ASKED_ORIGIN}" -ne 0 ]; then
    echo "PRECONDITION FAILED: origin could not be asked for the target branch '${TARGET_BRANCH}'. Nothing was changed. Git's reason is above." >&2
    exit 1
fi
if ! git rev-parse --verify --quiet "refs/remotes/origin/${TARGET_BRANCH}^{commit}" >/dev/null; then
    echo "PRECONDITION FAILED: target branch '${TARGET_BRANCH}' is on origin, but this clone does not fetch it. Nothing was changed." >&2
    echo "Add it with 'git remote set-branches --add origin ${TARGET_BRANCH}' and 'git fetch origin', then run rebase again." >&2
    exit 1
fi

# From here to the end of this step, no step of another run looks at this
# repository or claims a checkout in it.
if ! take_rebase_lock "$(pwd -P)"; then
    exit 1
fi

if [ -n "${SOURCE_FROM_INPUT}" ]; then
    SOURCE_BRANCH="${SOURCE_FROM_INPUT}"
else
    SOURCE_BRANCH=$(git branch --show-current)
    if [ -z "${SOURCE_BRANCH}" ]; then
        echo "PRECONDITION FAILED: not on a named branch (detached HEAD)." >&2
        exit 1
    fi
fi

# Git allows a branch to be checked out in one place only, so a branch that is open in a linked
# worktree is rebased there and the caller's own checkout stays as it is. Any other branch is
# rebased in the caller's checkout.
WORKSPACE=$(pwd -P)
RUN_DIRECTORY="${WORKSPACE}"
if [ "$(git branch --show-current)" != "${SOURCE_BRANCH}" ]; then
    OPEN_IN=$(git worktree list --porcelain | awk -v ref="branch refs/heads/${SOURCE_BRANCH}" '
        /^worktree / { directory = substr($0, 10) }
        $0 == ref { print directory; exit }
    ')
    if [ -n "${OPEN_IN}" ]; then
        # A run reaches only the files under its workspace.
        if [[ "${OPEN_IN}" != "${WORKSPACE}/"* ]] || [ ! -d "${OPEN_IN}" ]; then
            echo "PRECONDITION FAILED: branch '${SOURCE_BRANCH}' is open in the worktree '${OPEN_IN}', which this run cannot reach." >&2
            echo "Move the worktree inside '${WORKSPACE}' with 'git worktree move', or close it with 'git worktree remove' ('git worktree prune' if its folder is gone)." >&2
            exit 1
        fi
        RUN_DIRECTORY="${OPEN_IN}"
    fi
fi
cd "${RUN_DIRECTORY}"

OPERATION=$(operation_in_progress "${RUN_DIRECTORY}")

# Another run may be at work in this working tree: both would switch its
# branches, and this run's record would replace the other's. A record counts
# for as long as the branch it names exists. A run that ended well deleted
# both, and the way back that a stopped run prints deletes the branch. This
# check comes before the one for an operation in progress, which may be the
# other run's own rebase and must not be aborted on this run's advice.
STATE_FILE=$(rebase_state_file "${RUN_DIRECTORY}")
if [ -f "${STATE_FILE}" ]; then
    OTHER_RUN=$(recorded_value "${STATE_FILE}" REBASE_RUN_ID)
    OTHER_SOURCE=$(recorded_value "${STATE_FILE}" REBASE_SOURCE_BRANCH)
    OTHER_COPY=$(recorded_value "${STATE_FILE}" REBASE_TEMP_BRANCH)
    if [ "${OTHER_RUN}" != "${RUN_ID}" ] && [ -n "${OTHER_COPY}" ] && git show-ref --verify --quiet "refs/heads/${OTHER_COPY}"; then
        echo "PRECONDITION FAILED: another rebase run, of '${OTHER_SOURCE}', is at work in '${RUN_DIRECTORY}', or stopped there before it finished: its branch '${OTHER_COPY}' exists. Nothing was changed." >&2
        echo "If that run is still working, wait for it to end. If it has stopped, go back with 'git checkout ${OTHER_SOURCE}'. If '${OTHER_COPY}' holds commits you want to keep, rename it with 'git branch -m ${OTHER_COPY} <new name>'; otherwise delete it with 'git branch -D ${OTHER_COPY}'. Then run rebase again." >&2
        if [ -n "${OPERATION}" ]; then
            echo "A ${OPERATION} is in progress there. If the other run has stopped, finish or abort it first; aborting a rebase discards uncommitted changes to tracked files." >&2
        fi
        exit 1
    fi
fi

# A run that works in another working tree keeps its record there, but its copy
# is a branch of the whole repository. Going on would switch this checkout and
# stop that run, and the next step refuses an existing copy anyway.
COPY="${SOURCE_BRANCH}-rebase"
if git show-ref --verify --quiet "refs/heads/${COPY}"; then
    COPY_OPEN_IN=$(git worktree list --porcelain | awk -v ref="branch refs/heads/${COPY}" '
        /^worktree / { directory = substr($0, 10) }
        $0 == ref { print directory; exit }
    ')
    COPY_REBASED_IN=$(being_rebased_in "${COPY}")
    if [ -n "${COPY_OPEN_IN}" ]; then
        # Git checks a branch out in one place only, so where the source is
        # open elsewhere the worktree can only let go of the copy.
        LEAVE_COPY="checkout ${SOURCE_BRANCH}"
        if [ -n "$(checked_out_in "${SOURCE_BRANCH}")" ]; then
            LEAVE_COPY="checkout --detach"
        fi
        echo "PRECONDITION FAILED: branch '${COPY}' already exists and is checked out in '${COPY_OPEN_IN}'. Another rebase run may be at work there. Nothing was changed." >&2
        echo "If a run is still working there, wait for it to end. Otherwise first switch that worktree back with 'git -C \"${COPY_OPEN_IN}\" ${LEAVE_COPY}'." >&2
    elif [ -n "${COPY_REBASED_IN}" ]; then
        echo "PRECONDITION FAILED: branch '${COPY}' already exists and is in the middle of a rebase in '${COPY_REBASED_IN}'. Another rebase run is probably resolving conflicts there. Nothing was changed." >&2
        echo "Wait for that run to end. If no run is working there, first end that rebase with 'git -C \"${COPY_REBASED_IN}\" rebase --abort', which discards uncommitted changes to tracked files there, and switch that worktree away from '${COPY}'." >&2
    else
        echo "PRECONDITION FAILED: branch '${COPY}' already exists, from an earlier run or your own. Another rebase run may be at work with it. Nothing was changed." >&2
        echo "If a run is still working, wait for it to end." >&2
    fi
    echo "If it holds commits you want to keep, rename it with 'git branch -m ${COPY} <new name>'. Otherwise delete it with 'git branch -D ${COPY}'. Then run rebase again." >&2
    exit 1
fi

# The run switches branches in this working tree and rebases there. That would
# cancel or abort an operation the caller has open in it, so stop before
# anything is switched.
if [ -n "${OPERATION}" ]; then
    echo "PRECONDITION FAILED: a ${OPERATION} is in progress in '${RUN_DIRECTORY}'. Finish or abort it, then run rebase again." >&2
    exit 1
fi

# Verify the working tree the rebase runs in is clean.
if [ -n "$(git status --porcelain)" ]; then
    echo "PRECONDITION FAILED: working tree '${RUN_DIRECTORY}' is dirty. Commit or stash changes first." >&2
    exit 1
fi

# Git overwrites an ignored file where a commit that it checks out has a file.
# The switch below checks out the source branch, and the rebase the target and
# every commit that it replays. A branch that exists on origin only is as
# origin has it.
SOURCE_COMMITS="refs/heads/${SOURCE_BRANCH}"
if ! git rev-parse --verify --quiet "${SOURCE_COMMITS}" >/dev/null; then
    SOURCE_COMMITS="refs/remotes/origin/${SOURCE_BRANCH}"
fi
if git rev-parse --verify --quiet "${SOURCE_COMMITS}" >/dev/null; then
    if ! python3 "${SCRIPT_DIR}/files-in-the-way.py" "refs/remotes/origin/${TARGET_BRANCH}" "${SOURCE_COMMITS}"; then
        exit 1
    fi
fi

if [ "$(git branch --show-current)" != "${SOURCE_BRANCH}" ]; then
    if git rev-parse --verify --quiet "refs/heads/${SOURCE_BRANCH}" >/dev/null; then
        git checkout "${SOURCE_BRANCH}" >&2
    elif git rev-parse --verify --quiet "refs/remotes/origin/${SOURCE_BRANCH}" >/dev/null; then
        git checkout -b "${SOURCE_BRANCH}" "origin/${SOURCE_BRANCH}" >&2
    else
        echo "PRECONDITION FAILED: source branch '${SOURCE_BRANCH}' does not exist locally or on origin." >&2
        exit 1
    fi
fi

# Confirm source has commits ahead of the resolved target.
COMMITS_AHEAD=$(git log "origin/${TARGET_BRANCH}..HEAD" --oneline | wc -l | tr -d '[:space:]')
if [ "${COMMITS_AHEAD}" -eq 0 ]; then
    echo "PRECONDITION FAILED: '${SOURCE_BRANCH}' has no commits ahead of 'origin/${TARGET_BRANCH}'. Nothing to rebase." >&2
    exit 1
fi

# Record what the run starts from. The later steps compare the checkout with
# this before they act, because the caller can change it while the run works.
# Values are written with %q because the later steps `source` this file, and a
# branch name may hold characters that the shell would act on.
{
    printf 'REBASE_SOURCE_BRANCH=%q\n' "${SOURCE_BRANCH}"
    printf 'REBASE_SOURCE_TIP=%q\n' "$(git rev-parse HEAD)"
    printf 'REBASE_TEMP_BRANCH=%q\n' "${SOURCE_BRANCH}-rebase"
    printf 'REBASE_RUN_ID=%q\n' "${RUN_ID}"
    printf 'REBASE_TARGET_BRANCH=%q\n' "${TARGET_BRANCH}"
    printf 'REBASE_TARGET_TIP=%q\n' "$(git rev-parse "origin/${TARGET_BRANCH}^{commit}")"
} >"${STATE_FILE}.new"
# A record that is cut off, as on a full disk, must not take the place of one.
mv "${STATE_FILE}.new" "${STATE_FILE}"

echo "Preconditions satisfied: source='${SOURCE_BRANCH}', target='${TARGET_BRANCH}', commits ahead=${COMMITS_AHEAD}, directory='${RUN_DIRECTORY}'."
python3 - "${SOURCE_BRANCH}" "${TARGET_BRANCH}" "${RUN_DIRECTORY}" <<'PYTHON'
import json, os, sys
names = ("source_branch", "target_branch", "directory")
with open(os.environ["ARTALIZED_OUTPUT_FILE"], "w", encoding="utf-8") as output:
    json.dump(dict(zip(names, sys.argv[1:])), output)
PYTHON
