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
# Validates the run parameters WITHOUT touching the caller's working tree. The
# optimization runs in a dedicated scratch worktree (created by the next node),
# so this script never checks out the source branch in the caller's tree, no
# longer requires the caller's tree to be clean, and tolerates a repository
# with no `origin` remote:
#   - refuses a source_branch that is not a local branch, and says how to
#     create it when it exists on origin
#   - refuses when a branch of the user's already has the name of the scratch
#     branch, `<source>-optimize` (worktree-isolated strategy only)
#   - refuses when source_branch is checked out in another linked worktree
#   - refuses when a merge, rebase, cherry-pick, revert or bisect is in
#     progress on source_branch in the caller's tree
#   - resolves the target ref (origin/<target> when present, else local <target>)
#   - confirms the source ref has commits ahead of the resolved target ref
#   - resolves and normalizes the rewrite strategy (worktree-isolated or
#     lightweight) and persists it, along with the source ref's resolved
#     commit sha, for every downstream node to branch on
#
# Stdin: JSON map {"source_branch": "<value-or-empty>",
#                  "target_branch": "<value-or-empty>", "mode": "<default|2-pass>",
#                  "strategy": "<lightweight|worktree-isolated|empty>"}
#        — the pipeline's external `inputs:`, supplied by the caller at trigger
#        time. `source_branch` selects which branch to optimize; when omitted
#        the caller's current branch is used as the source (resolved by ref,
#        still without switching the tree). `strategy` is operator
#        configuration resolved via `${config.strategy}`, not a trigger-time
#        input.
# Stdout: the resolved target ref name on its own line (next node's stdin).
# Side effects: writes run state to the shared optimize.state file.

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=_optimize-common.sh
source "${SCRIPT_DIR}/_optimize-common.sh"

usage() {
    cat <<'EOF' >&2
Usage: check-preconditions.sh

Reads a JSON map on stdin with fields source_branch, target_branch and mode and
verifies all preconditions for the optimize pipeline without mutating the
caller's working tree. Exits non-zero on any failure.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    usage
    exit 0
fi

INPUT=$(cat)

PARSED=$(printf '%s' "${INPUT}" | python3 -c '
import json, sys
raw = sys.stdin.read()
source = ""
target = ""
mode = ""
strategy = ""
if raw.strip():
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            source = (data.get("source_branch") or "").strip()
            target = (data.get("target_branch") or "").strip()
            mode = (data.get("mode") or "").strip()
            strategy = (data.get("strategy") or "").strip()
        else:
            target = str(data).strip()
    except (json.JSONDecodeError, ValueError):
        target = raw.strip()
print(source)
print(target)
print(mode)
print(strategy)
' 2>/dev/null)
SOURCE_FROM_INPUT=$(printf '%s\n' "${PARSED}" | sed -n '1p')
TARGET_FROM_INPUT=$(printf '%s\n' "${PARSED}" | sed -n '2p')
MODE_FROM_INPUT=$(printf '%s\n' "${PARSED}" | sed -n '3p')
STRATEGY_FROM_INPUT=$(printf '%s\n' "${PARSED}" | sed -n '4p')

# Mode validation.
MODE="${MODE_FROM_INPUT:-default}"
case "${MODE}" in
    default|2-pass) ;;
    *)
        echo "PRECONDITION FAILED: mode must be 'default' or '2-pass', got '${MODE}'." >&2
        exit 1
        ;;
esac

# Strategy normalization. Deliberately asymmetric with the `mode` check above,
# which hard-fails on an invalid value: `mode` selects a rewrite *semantic* the
# caller asked for, so guessing would silently do the wrong thing, while
# `strategy` selects a performance-equivalent execution path whose fallback is
# the safe default, so a warning keeps the fallback visible without failing a
# run over an operator typo. An empty value is the "setting absent" case and
# must NOT warn — an unconfigured workspace is normal, not an error.
STRATEGY="${STRATEGY_FROM_INPUT:-}"
case "${STRATEGY}" in
    lightweight|worktree-isolated) ;;
    "")
        STRATEGY="worktree-isolated"
        ;;
    *)
        echo "WARNING: unrecognised strategy '${STRATEGY}'; falling back to 'worktree-isolated'." >&2
        STRATEGY="worktree-isolated"
        ;;
esac

# Best-effort remote refresh: a repository with no `origin` (or no remote at
# all) is fully supported, so a failed/absent update is non-fatal.
if git remote | grep -q .; then
    git remote update >&2 || echo "WARNING: 'git remote update' failed; continuing with local refs." >&2
fi

# Resolve the source branch. When omitted, default to the caller's current
# branch — resolved as a ref, NOT by checking it out.
if [[ -n "${SOURCE_FROM_INPUT}" ]]; then
    SOURCE_BRANCH=$(local_branch_named "${SOURCE_FROM_INPUT}")
else
    SOURCE_BRANCH=$(git branch --show-current)
    if [[ -z "${SOURCE_BRANCH}" ]]; then
        echo "PRECONDITION FAILED: no source_branch given and the caller is in detached HEAD." >&2
        exit 1
    fi
fi

# optimize rewrites a local branch. A branch that exists only on origin has
# nothing to move at the end, so the run stops here and not after the rewrite.
if ! git show-ref --verify --quiet "refs/heads/${SOURCE_BRANCH}"; then
    if git show-ref --verify --quiet "refs/remotes/origin/${SOURCE_BRANCH}"; then
        echo "PRECONDITION FAILED: source branch '${SOURCE_BRANCH}' exists on origin but not locally, and optimize rewrites a local branch." >&2
        echo "Create it with 'git branch ${SOURCE_BRANCH} origin/${SOURCE_BRANCH}', then run optimize again. Nothing was changed." >&2
    else
        echo "PRECONDITION FAILED: source branch '${SOURCE_BRANCH}' does not exist locally or on origin." >&2
    fi
    exit 1
fi
# The branch, also when a tag has its name: git would read the tag.
SOURCE_REF=$(name_for_git "${SOURCE_BRANCH}" "refs/heads/${SOURCE_BRANCH}")

# The worktree-isolated strategy builds the rewrite on a scratch branch named
# `<source>-optimize`. A branch with that name that optimize did not create is
# the user's: the run stops here and leaves it alone.
TEMP_BRANCH="${SOURCE_BRANCH}-optimize"
if [[ "${STRATEGY}" == "worktree-isolated" ]] && scratch_name_is_taken "${TEMP_BRANCH}" "$(scratch_worktree_path "${TEMP_BRANCH}")"; then
    report_scratch_name_taken "PRECONDITION FAILED" "${TEMP_BRANCH}"
    exit 1
fi

# Pin the source ref's resolved commit sha now, before any other node runs.
# This is the lightweight path's only handle on the original content — it
# never checks the source branch out, so it cannot re-derive this later from a
# HEAD.
SOURCE_TIP=$(git rev-parse "${SOURCE_REF}^{commit}")

# The rewrite happens on a fresh `<source>-optimize` branch in a scratch
# worktree, so the source branch being checked out in the CALLER's own tree is
# fine: apply moves the branch to the rewritten commits and leaves the files
# and the index as they are, uncommitted changes included. But a source branch
# checked out in a DIFFERENT linked worktree is refused: apply cannot move a
# ref that another worktree owns, and moving it anyway would change a branch
# under its user.
CALLER_WT=$(caller_worktree_path)
HOLDING_WT=$(worktree_holding_branch "${SOURCE_BRANCH}")
if [[ -n "${HOLDING_WT}" && "${HOLDING_WT}" != "${CALLER_WT}" ]]; then
    echo "PRECONDITION FAILED: source branch '${SOURCE_BRANCH}' is checked out in another worktree:" >&2
    echo "  ${HOLDING_WT}" >&2
    echo "Detach or remove that worktree before optimizing this branch." >&2
    exit 1
fi

# A merge, rebase, cherry-pick, revert or bisect that is open on the source
# branch in the caller's tree would be left pointing at history the rewrite
# replaces, so the run stops here, before it creates or moves anything.
OPERATION=$(operation_in_progress_on_branch "${CALLER_WT}" "${SOURCE_BRANCH}")
if [[ -n "${OPERATION}" ]]; then
    echo "PRECONDITION FAILED: a ${OPERATION} is in progress on '${SOURCE_BRANCH}' in '${CALLER_WT}'." >&2
    echo "Finish or abort it, then run optimize again. Your branch and your files are unchanged." >&2
    exit 1
fi

# Resolve the target ref, falling back to a local branch when no origin exists.
if [[ -n "${TARGET_FROM_INPUT}" ]]; then
    TARGET_BRANCH=$(local_branch_named "${TARGET_FROM_INPUT}")
else
    TARGET_BRANCH=$(python3 "$(dirname "${BASH_SOURCE[0]}")/../../../scripts/mainline.py")
fi

if ! TARGET_REF=$(resolve_target_ref "${TARGET_BRANCH}"); then
    echo "PRECONDITION FAILED: target branch '${TARGET_BRANCH}' does not exist locally or on origin." >&2
    exit 1
fi

COMMITS_AHEAD=$(git rev-list --count "${TARGET_REF}..${SOURCE_REF}")
if [[ "${COMMITS_AHEAD}" -eq 0 ]]; then
    echo "PRECONDITION FAILED: '${SOURCE_BRANCH}' has no commits ahead of '${TARGET_REF}'. Nothing to optimize." >&2
    exit 1
fi

# The rewrite starts where the branch left the target. Starting at the target's
# tip would undo, in the new commits, whatever the target gained since then.
if ! BASE_COMMIT=$(git merge-base "${TARGET_REF}" "${SOURCE_REF}"); then
    echo "PRECONDITION FAILED: '${SOURCE_BRANCH}' and '${TARGET_REF}' have no common history." >&2
    exit 1
fi

STATE_FILE=$(optimize_state_file)
# Values are written with %q because the later nodes `source` this file, and a
# branch name or path may hold characters that the shell would act on.
{
    printf 'SOURCE_BRANCH=%q\n' "${SOURCE_BRANCH}"
    printf 'SOURCE_REF=%q\n' "${SOURCE_REF}"
    printf 'TARGET_BRANCH=%q\n' "${TARGET_BRANCH}"
    printf 'TARGET_REF=%q\n' "${TARGET_REF}"
    printf 'BASE_COMMIT=%s\n' "${BASE_COMMIT}"
    printf 'MODE=%s\n' "${MODE}"
    printf 'CALLER_WT=%q\n' "${CALLER_WT}"
    printf 'PRE_COMMITS_AHEAD=%s\n' "${COMMITS_AHEAD}"
    printf 'STRATEGY=%s\n' "${STRATEGY}"
    printf 'SOURCE_TIP=%s\n' "${SOURCE_TIP}"
} >"${STATE_FILE}"

echo "Preconditions satisfied: source='${SOURCE_BRANCH}' (ref ${SOURCE_REF}), target='${TARGET_REF}', mode='${MODE}', strategy='${STRATEGY}', commits ahead=${COMMITS_AHEAD}." >&2
echo "${TARGET_REF}"
