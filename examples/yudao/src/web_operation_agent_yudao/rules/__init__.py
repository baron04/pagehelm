"""Compiled Java/UI source rules and repository source."""
from __future__ import annotations

import importlib

_EXPORTS = {
    "EntitySource": ".source",
    "ListView": ".ui_source",
    "UiSource": ".ui_source",
    "YudaoSource": ".source",
    "repository_source": ".repository",
    "repository_tree": ".repository",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name, __name__)
    return getattr(module, name)
