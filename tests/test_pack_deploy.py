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

"""The released pack content deploys into a workspace with its node definitions intact.

Moved from the artalized repository's ``pipeline/tests/test_deploy.py`` together with the
pack: they deploy this pack's real ``nodes/`` into a throwaway workspace and check the
deployed ``commit`` node and ``rebase`` directory bundle.
"""

import json
from pathlib import Path

import pytest
import yaml

deploy = pytest.importorskip("artalized_pipeline.deploy")


def _deployed_node(workspace: Path, node: str) -> Path:
    return workspace / ".artalized" / "packs-fetched" / "git-ops" / "nodes" / node


def test_commit_node_deploys(platform_root: Path, tmp_path: Path) -> None:
    deploy.deploy_pack(platform_root, "git-ops", tmp_path)

    node_yaml = _deployed_node(tmp_path, "commit") / "node.yaml"
    assert node_yaml.exists()
    assert "type" in yaml.safe_load(node_yaml.read_text())


def test_rebase_bundle_deploys_with_every_required_file(
    platform_root: Path, tmp_path: Path
) -> None:
    deploy.deploy_pack(platform_root, "git-ops", tmp_path)

    bundle = _deployed_node(tmp_path, "rebase")
    for relative in (
        "node.yaml",
        "context.md",
        "contract.json",
        "scripts/_rebase-common.sh",
        "scripts/check-preconditions.sh",
        "scripts/create-temp-branch.sh",
        "scripts/attempt-rebase.sh",
        "scripts/apply-to-working.sh",
        "scripts/push-to-remote.sh",
        "scripts/files-in-the-way.py",
        "scripts/left-out-commits.py",
    ):
        assert (bundle / relative).exists(), relative
    contract = json.loads((bundle / "contract.json").read_text())
    assert "source_branch" in contract
    assert "target_branch" in contract
