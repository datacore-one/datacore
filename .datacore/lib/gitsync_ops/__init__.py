"""Modular helper package for gitsync (DIP-0051).

Provides merge/adoption, space/code sync, and reporting helpers while resolving
cross-module references through the bound ``gitsync`` facade so monkeypatching
attributes on ``gitsync`` works seamlessly.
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
    """Bind the canonical ``gitsync`` facade without clobbering an existing import."""
    global _FACADE
    target = module if module is not None else _DictProxy(namespace)
    if name == "gitsync" or _FACADE is None:
        _FACADE = target


def facade():
    """Return the bound ``gitsync`` facade module."""
    if _FACADE is not None:
        return _FACADE
    import gitsync
    return gitsync
