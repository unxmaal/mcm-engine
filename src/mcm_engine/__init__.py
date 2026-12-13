"""MCM Engine — Memory Context Management for AI coding sessions.

Public API:
    MCMServer   — Main server class
    MCMConfig   — Configuration dataclass
    MCMPlugin   — Base class for plugins
    SearchScope — Dataclass for plugin search integration
    KnowledgeDB — SQLite wrapper (for plugin use)
    load_config — Load config from YAML + env vars
"""
from importlib.metadata import PackageNotFoundError, version as _dist_version

# A hook process lives for one event; the public names load on first use (#266).
_LAZY = {
    "MCMServer": "server",
    "MCMConfig": "config", "NudgeConfig": "config", "load_config": "config",
    "MCMPlugin": "plugin", "SearchScope": "plugin",
    "KnowledgeDB": "db",
    "MandatoryStopError": "tracker",
}

__all__ = [
    "MCMServer",
    "MCMConfig",
    "NudgeConfig",
    "MCMPlugin",
    "SearchScope",
    "KnowledgeDB",
    "MandatoryStopError",
    "load_config",
]

try:
    __version__ = _dist_version("mcm-engine")
except PackageNotFoundError:
    __version__ = "0.0.0-dev"


def __getattr__(name: str):
    mod = _LAZY.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module
    value = getattr(import_module(f".{mod}", __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY))
