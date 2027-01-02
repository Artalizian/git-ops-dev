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
"""Print the local branch that a name means, or an empty line when no local branch has it.

Git's short name of a branch that shares its name with a tag is `heads/<name>`, and a caller
that lists branches that way passes it on. The shell steps ask here, so that they read such a
name as `land` and `update` do.
"""

import sys
from pathlib import Path

import branch_topology

if __name__ == "__main__":
    source = branch_topology.GitSource(Path.cwd())
    sys.stdout.write((branch_topology.local_branch_name(source, sys.argv[1]) or "") + "\n")
