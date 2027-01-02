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

"""Refuse a rebase that would overwrite a file that git does not track.

Git overwrites an ignored file without asking when a commit it checks out has a
file in the same place, and deletes it when the checkout moves on. The rebase
checks out the target and every commit that it replays, so this looks first,
with the check that `land` and `update` use.

Usage: files-in-the-way.py <onto> <branch>, run in the checkout that is
rebased. Both are given as git resolves them. Exits with 1 and the refusal on
stderr when a file is in the way.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import pipeline_ops


def main() -> None:
    onto, branch = sys.argv[1:]
    try:
        pipeline_ops.require_nothing_in_the_way_of_rebase(Path.cwd(), onto, branch)
    except pipeline_ops.PlanError as error:
        pipeline_ops.fail(f"{error}.")


if __name__ == "__main__":
    main()
