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

# The first step of another run must not look at this checkout between the
# checks below and the making of the copy.
if ! take_rebase_lock "${RUN_DIRECTORY}"; then
    exit 1
fi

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
TEMP_BRANCH="${REBASE_TEMP_BRANCH}"

# `git checkout -b` cancels a merge, cherry-pick or revert, so look first.
OPERATION=$(operation_in_progress "${RUN_DIRECTORY}")
if [ -n "${OPERATION}" ]; then
    echo "ERROR: a ${OPERATION} is in progress in '${RUN_DIRECTORY}', so the rebase was not started. Nothing was changed. Finish or abort it, then run rebase again." >&2
    exit 1
fi

# The temp branch must start from the branch the first step checked, at the
# commit it checked. A checkout that is on another branch by now would
# otherwise have that branch rebased.
if [ "$(git branch --show-current)" != "${SOURCE_BRANCH}" ]; then
    echo "ERROR: '${RUN_DIRECTORY}' is on $(checked_out_description "${RUN_DIRECTORY}") and no longer on '${SOURCE_BRANCH}', so the rebase was not started." >&2
    echo "Nothing was changed. Run rebase again." >&2
    exit 1
fi
if [ "$(git rev-parse HEAD)" != "${REBASE_SOURCE_TIP}" ]; then
    echo "ERROR: '${SOURCE_BRANCH}' moved since the run checked it, so the rebase was not started." >&2
    echo "Nothing was changed. Run rebase again." >&2
    exit 1
fi

# Refuse to proceed if the temp branch already exists.
if git show-ref --verify --quiet "refs/heads/${TEMP_BRANCH}"; then
    echo "ERROR: branch '${TEMP_BRANCH}' already exists, from an earlier run or your own." >&2
    echo "If it holds commits you want to keep, rename it with 'git branch -m ${TEMP_BRANCH} <new name>'. Otherwise delete it with 'git branch -D ${TEMP_BRANCH}'." >&2
    exit 1
fi

git checkout -b "${TEMP_BRANCH}" >&2
echo "Created temp branch '${TEMP_BRANCH}' from '${SOURCE_BRANCH}'."
