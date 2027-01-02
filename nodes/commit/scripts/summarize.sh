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
# Pipeline node: summarize (success-path terminal).
#
# Synthesizes a human-readable result of the commit run so a completed run
# yields a structured summary rather than a terse token (as the summarize node
# of optimize does). Reports the branch, each created commit (short-SHA,
# message, and the number of files it touched), and the push disposition. Its
# stdout is the node output, persisted to node_runs.output and surfaced in the
# UI run monitor. Read-only with respect to git; consumes and deletes the
# shared state file.
#
# Stdin: ignored (consumed and discarded).
# Stdout: the human-readable commit summary block.

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=_commit-common.sh
source "${SCRIPT_DIR}/_commit-common.sh"

usage() {
    cat <<'EOF' >&2
Usage: summarize.sh

Emits a human-readable summary of the completed commit run (branch, the new
commit list with per-commit file counts, and the push disposition). Reads the
shared commit.state file plus live git; deletes commit.state when done.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    usage
    exit 0
fi

cat >/dev/null || true

STATE_FILE=$(commit_state_file)
if [[ ! -f "${STATE_FILE}" ]]; then
    echo "ERROR: state file not found at '${STATE_FILE}'. The pipeline state is gone — cannot build a summary." >&2
    exit 1
fi

# shellcheck disable=SC1090
source "${STATE_FILE}"

COMMITS_CREATED="${COMMITS_CREATED:-0}"
BRANCH_LABEL="${CURRENT_BRANCH:-<detached>}"

# Decode the base64-packed "<sha>\t<subject>" commit list recorded by
# execute-plan (empty when nothing was recorded).
if [[ -n "${CREATED_COMMITS_B64:-}" ]]; then
    CREATED_COMMITS=$(printf '%s' "${CREATED_COMMITS_B64}" | base64 --decode)
else
    CREATED_COMMITS=""
fi

case "${PUSH_DISPOSITION:-}" in
    pushed|pushed-set-upstream) PUSH_LINE="pushed to upstream" ;;
    skipped-rebase-in-progress) PUSH_LINE="skipped (rebase in progress)" ;;
    skipped-detached-head) PUSH_LINE="skipped (detached HEAD)" ;;
    skipped-no-remote) PUSH_LINE="skipped (no remote configured)" ;;
    skipped-https) PUSH_LINE="skipped (origin is an https address, which needs your own login)" ;;
    failed) PUSH_LINE="FAILED" ;;
    *) PUSH_LINE="not attempted" ;;
esac

{
    printf 'commit: commits created\n'
    printf '\n'
    printf '  Branch        : %s\n' "${BRANCH_LABEL}"
    printf '  Guard action  : %s\n' "${GUARD_ACTION:-none}"
    printf '  Strategy      : %s\n' "${STAGING_STRATEGY:-unknown}"
    printf '  Commits       : %s\n' "${COMMITS_CREATED}"
    printf '\n'
    printf '  New commits:\n'
    if [[ -n "${CREATED_COMMITS:-}" ]]; then
        while IFS=$'\t' read -r sha message; do
            if [[ -z "${sha}" ]]; then
                continue
            fi
            file_count=$(git show --name-only --pretty=format: "${sha}" | grep -c . || true)
            printf '    %s  %s  (%s file(s))\n' "${sha}" "${message}" "${file_count}"
        done <<<"${CREATED_COMMITS}"
    fi
    printf '\n'
    printf '  Push          : %s\n' "${PUSH_LINE}"
    if [[ "${PUSH_DISPOSITION:-}" == "skipped-https" ]]; then
        printf '\n'
        printf '  Push them with: git push -u origin refs/heads/%s\n' "${CURRENT_BRANCH}"
    fi
    if [[ "${PUSH_DISPOSITION:-}" == "skipped-detached-head" ]]; then
        printf '\n'
        if [[ "${GUARD_ACTION:-}" == "detach" ]]; then
            printf '  You were on %s, so the commits are on no branch yet.\n' "${MAINLINE_BRANCH:-the main branch}"
        else
            printf '  You were on no branch, so the commits are on no branch yet.\n'
        fi
        printf '  Keep them with: git switch -c <new-branch-name>\n'
    fi
}

# Tidy up the run-scoped state file now that the terminal node consumed it.
rm -f "${STATE_FILE}"
