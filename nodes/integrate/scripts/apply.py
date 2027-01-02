#!/usr/bin/env python3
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

"""Fast-forward the target to the approved result, if it has not moved."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import integration
import origin
import pipeline_ops


def _fast_forward(target: str, old: str, new: str) -> None:
    """Move *target* from *old* to *new*, along with the working tree that has it open."""
    listing = pipeline_ops.git("worktree", "list", "--porcelain")
    if f"branch refs/heads/{target}" not in listing.splitlines():
        pipeline_ops.git("update-ref", f"refs/heads/{target}", new, old)
        return
    directory = pipeline_ops.directory_of(target)
    if not os.access(directory, os.W_OK):
        raise pipeline_ops.PlanError(
            f"'{target}' is open in {directory}, which this run cannot write to"
        )
    if pipeline_ops.git(
        "status", "--porcelain", "--untracked-files=no", directory=directory
    ).strip():
        raise pipeline_ops.PlanError(f"{directory} has uncommitted changes; nothing was changed")
    # What only the folder of a submodule holds goes without a word when a file
    # takes its place, and the result can hold files that no branch had at the start.
    pipeline_ops.require_nothing_in_the_way_of([old, new], directory)
    # An ignored file of the user's is not git's to overwrite.
    pipeline_ops.git(
        "merge", "--ff-only", "--no-overwrite-ignore", "--quiet", new, directory=directory
    )


def main() -> None:
    payload = pipeline_ops.read_payload()
    kept = ""
    try:
        state = integration.load_state(payload)
        target, old = state["target"], state["target_sha"]
        with pipeline_ops.exclusive_write(f"integrate into {target}"):
            moved = integration.resolve_commit(f"refs/heads/{target}") != old
            if not moved:
                _fast_forward(target, old, state["integration_head"])
                kept = integration.delete_branch(
                    state["integration_branch"], state["integration_head"]
                )
    except pipeline_ops.PlanError as error:
        pipeline_ops.fail(f"integrate: {error}")
        return
    if moved:
        message = (
            f"'{target}' moved during the run, so nothing was changed. The result is on "
            f"'{state['integration_branch']}'; run the integration again."
        )
    else:
        message = f"'{target}' was fast-forwarded to the integration result. {kept}".strip()
    obstacle = "" if moved else origin.push_obstacle()
    if obstacle == "https":
        message += (
            " It is not pushed, because origin is an https address, which needs your own login."
            f" Push it with: git push origin refs/heads/{target}"
        )
    print(message)
    integration.write_outputs(
        applied=not moved,
        can_push=not moved and not obstacle,
        target=target,
        commit=state["integration_head"],
        message=message,
    )


if __name__ == "__main__":
    main()
