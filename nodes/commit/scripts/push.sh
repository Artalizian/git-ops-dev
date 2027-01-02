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
# Pipeline node: push.
#
# Pushes the new commits to the configured upstream. It runs only when
# validate-commits found a branch and an origin it can push to.
# Records the push disposition to the shared state file for the summarize node.
#
# Stdin: passed through verbatim.
# Stdout: stdin re-emitted (chain continues to summarize).

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=_commit-common.sh
source "${SCRIPT_DIR}/_commit-common.sh"

usage() {
    cat <<'EOF' >&2
Usage: push.sh

Pushes the new commits to the configured upstream. Reads context from the shared
commit.state file.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    usage
    exit 0
fi

PASS_THROUGH=$(cat || true)

STATE_FILE=$(commit_state_file)
if [[ ! -f "${STATE_FILE}" ]]; then
    echo "ERROR: state file not found at '${STATE_FILE}'. check-preconditions.sh must run first." >&2
    exit 1
fi

# shellcheck disable=SC1090
source "${STATE_FILE}"

CURRENT=$(git branch --show-current)
if git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' >/dev/null 2>&1; then
    PUSH_COMMAND=(git push)
    PUSH_DISPOSITION="pushed"
else
    # No upstream set yet: push and set it in one step.
    # The full name: a tag can have the name of the branch.
    PUSH_COMMAND=(git push -u origin "refs/heads/${CURRENT}")
    PUSH_DISPOSITION="pushed-set-upstream"
fi
if ! "${PUSH_COMMAND[@]}" >&2; then
    printf 'PUSH_DISPOSITION=failed\n' >>"${STATE_FILE}"
    echo "ERROR: '${PUSH_COMMAND[*]}' failed. The commits are made; push them yourself." >&2
    exit 1
fi
echo "Pushed new commits to upstream (${PUSH_DISPOSITION})." >&2
printf 'PUSH_DISPOSITION=%s\n' "${PUSH_DISPOSITION}" >>"${STATE_FILE}"

if [[ -n "${PASS_THROUGH}" ]]; then
    printf '%s' "${PASS_THROUGH}"
fi
