"""Release-bound allowlisted source tree for build-time scanners and form analysis."""
from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path

from web_operation_agent.planning.sourcetree import SourceTree


def repository_tree(root: Path, release: str) -> SourceTree:
    """The release/allowlist boundary for build-time scanners and on-demand form compilation."""
    if not release.strip():
        raise ValueError("repository source requires the deployed release")
    policy = json.loads(files("web_operation_agent_yudao").joinpath(
        "policies", "repository.json").read_text(encoding="utf-8"))
    policy["release"] = release
    tree = SourceTree(policy, root.resolve())
    if not tree.available():
        raise ValueError("configured repository source is unavailable")
    return tree


__all__ = ["repository_tree"]
