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
"""Stop before the checkout in the current directory is switched over a file git does not track.

Takes the ref that the checkout is switched to. Prints nothing when no file is in the way.
Otherwise it names the files on stderr and ends with exit 1. It does the same for work in a
submodule that git would move along with the switch, which it does when `submodule.recurse` is set.
"""

import sys
from pathlib import Path

import pipeline_ops

if __name__ == "__main__":
    try:
        pipeline_ops.require_nothing_in_the_way_of_switch(sys.argv[1], Path.cwd())
        pipeline_ops.require_no_work_in_submodules_that_move(sys.argv[1], Path.cwd())
    except pipeline_ops.PlanError as error:
        pipeline_ops.fail(str(error))
