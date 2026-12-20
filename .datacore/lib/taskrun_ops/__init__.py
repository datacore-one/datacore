"""Modular helper package for taskrun (DIP-0011).

Provides approval/pause/escape guards, morning/process-mark guards, task/run
execution lifecycle, and CLI helpers while resolving cross-module references
through the bound ``taskrun`` facade so monkeypatching attributes on
``taskrun`` works seamlessly.
"""


class _DictProxy:
    """Attribute view over a module namespace dict when not registered in sys.modules."""

    def __init__(self, namespace: dict):
        self._ns = namespace

    def __getattr__(self, name: str):
        try:
            return self._ns[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


_FACADE = None


def bind(name: str, module, namespace: dict):
    """Bind the canonical ``taskrun`` facade without clobbering an existing import."""
    global _FACADE
    target = module if module is not None else _DictProxy(namespace)
    if name == "taskrun" or _FACADE is None:
        _FACADE = target


def facade():
    """Return the bound ``taskrun`` facade module."""
    if _FACADE is not None:
        return _FACADE
    import taskrun
    return taskrun
