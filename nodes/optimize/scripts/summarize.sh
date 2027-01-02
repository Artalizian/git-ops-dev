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
# Pipeline node: summarize (terminal summary node).
#
# The success-path terminal node. Runs after apply-to-working + cleanup-side-branch
# have moved the source branch to the optimized history and torn down the scratch
# worktree. Synthesizes a human-readable summary of WHAT the optimization did so a
# completed run yields a result instead of a bare "cleaned" token. The summary is
# emitted on stdout and becomes the node's output (persisted to node_runs.output,
# surfaced in the UI run monitor). It is READ-ONLY with respect to git: it inspects
# refs and logs but never moves a branch or touches a worktree.
#
# Data sources:
#   - the shared optimize.state file (source/target/mode/strategy, captured
#     pre_tree, the pre-optimization commits-ahead count) — left in place by
#     cleanup-side-branch.sh so this terminal node can read it; this node
#     deletes it last.
#   - live git in the caller's repo (the source branch now points at the optimized
#     history, on both the worktree-isolated and lightweight strategies) for
#     the post-optimization tree, tip, and commit list.
#
# Stdin: ignored (consumed and discarded).
# Stdout: the human-readable optimization summary block.

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=_optimize-common.sh
source "${SCRIPT_DIR}/_optimize-common.sh"

usage() {
    cat <<'EOF' >&2
Usage: summarize.sh

Emits a human-readable summary of the completed optimize run (source/target/mode,
history before -> after, tree-integrity confirmation, the new commit list, and the
next-step force-push command). Reads the shared optimize.state file plus live git.
Read-only with respect to branches and worktrees; deletes optimize.state when done.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    usage
    exit 0
fi

cat >/dev/null || true

STATE_FILE=$(optimize_state_file)
if [[ ! -f "${STATE_FILE}" ]]; then
    echo "ERROR: state file not found at '${STATE_FILE}'. The pipeline state is gone — cannot build a summary." >&2
    exit 1
fi

# shellcheck disable=SC1090
source "${STATE_FILE}"

if [[ -z "${SOURCE_BRANCH:-}" ]]; then
    echo "ERROR: SOURCE_BRANCH not set in '${STATE_FILE}'." >&2
    exit 1
fi
if [[ -z "${TARGET_REF:-}" ]]; then
    echo "ERROR: TARGET_REF not set in '${STATE_FILE}'." >&2
    exit 1
fi

if ! git show-ref --verify --quiet "refs/heads/${SOURCE_BRANCH}"; then
    echo "ERROR: source branch '${SOURCE_BRANCH}' no longer exists; cannot summarize." >&2
    exit 1
fi

TARGET_BRANCH="${TARGET_BRANCH:-${TARGET_REF}}"
MODE="${MODE:-default}"
PRE_COMMITS_AHEAD="${PRE_COMMITS_AHEAD:-?}"

# The branch by its full name: a tag can have the same short name.
SOURCE_SHORT=$(git rev-parse --short "refs/heads/${SOURCE_BRANCH}")
POST_TREE=$(git rev-parse "refs/heads/${SOURCE_BRANCH}^{tree}")
POST_COMMITS_AHEAD=$(git rev-list --count "${TARGET_REF}..refs/heads/${SOURCE_BRANCH}")

# Tree-integrity line: the non-bypassable verify-tree-integrity gate already
# guaranteed the optimized tree is byte-identical to the pre-optimization tree.
# Re-state it here for the reader; flag the (should-be-impossible) divergence.
if [[ -n "${PRE_TREE:-}" && "${PRE_TREE}" == "${POST_TREE}" ]]; then
    INTEGRITY_LINE="verified identical (${PRE_TREE:0:7})"
elif [[ -n "${PRE_TREE:-}" ]]; then
    INTEGRITY_LINE="WARNING: tree changed (${PRE_TREE:0:7} -> ${POST_TREE:0:7})"
else
    INTEGRITY_LINE="post-tree ${POST_TREE:0:7} (no pre-tree recorded)"
fi

{
    printf 'optimize: optimization applied\n'
    printf '\n'
    printf '  Source branch : %s\n' "${SOURCE_BRANCH}"
    printf '  Target        : %s  (ref %s)\n' "${TARGET_BRANCH}" "${TARGET_REF}"
    printf '  Mode          : %s\n' "${MODE}"
    printf '  Strategy      : %s\n' "${STRATEGY:-worktree-isolated}"
    printf '  History       : %s commits -> %s commits\n' "${PRE_COMMITS_AHEAD}" "${POST_COMMITS_AHEAD}"
    printf '  Tree integrity: %s\n' "${INTEGRITY_LINE}"
    printf '  Source now at : %s\n' "${SOURCE_SHORT}"
    printf '\n'
    printf '  New history (%s..%s):\n' "${TARGET_REF}" "${SOURCE_BRANCH}"
    git log --format='    %h  %s' "${TARGET_REF}..refs/heads/${SOURCE_BRANCH}"
    printf '\n'
    printf '  Working tree  : untouched; only the branch moved\n'
    if [[ "${STRATEGY:-worktree-isolated}" == "lightweight" ]]; then
        printf '  Scratch       : none - lightweight rewrite materialized no worktree\n'
    else
        printf '  Scratch       : cleaned up (worktree + %s removed)\n' "${TEMP_BRANCH:-${SOURCE_BRANCH}-optimize}"
    fi
    printf '\n'
    printf '  Next step     : git push --force-with-lease origin refs/heads/%s\n' "${SOURCE_BRANCH}"
}

# Tidy up the run-scoped state file now that the terminal node has consumed it.
# A leftover here is harmless — check-preconditions.sh truncates it at the start
# of the next run — but the success path owns its own cleanup.
rm -f "${STATE_FILE}"
