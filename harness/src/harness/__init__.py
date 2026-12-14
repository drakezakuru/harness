"""Харнесс: цикл агента с встроенным JEV. Контракт — docs/КОНТРАКТ-ПОВЕДЕНИЯ.md."""

import sys
import warnings

__version__ = "0.1.14"

# The public shim imports this package as its implementation. Only a cold
# import through the legacy namespace should produce a deprecation warning.
if "sqwidix" not in sys.modules:
    warnings.warn("The 'harness' import is deprecated; use 'sqwidix' instead", DeprecationWarning)


class _RemoteCompatLoader:
    def __init__(self, target_spec):
        self.target_spec = target_spec

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        import importlib

        sys.modules[module.__name__] = importlib.import_module(self.target_spec.name)

    def get_code(self, fullname):
        return self.target_spec.loader.get_code(self.target_spec.name)


class _RemoteCompatFinder:
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith("harness."):
            return None
        from importlib.util import find_spec, spec_from_loader

        if find_spec("harness_remote") is None:
            return None
        try:
            remote_spec = find_spec("harness_remote." + fullname[len("harness."):])
        except ModuleNotFoundError:
            return None
        if remote_spec is None:
            return None
        alias = spec_from_loader(fullname, _RemoteCompatLoader(remote_spec), origin=remote_spec.origin)
        alias.submodule_search_locations = remote_spec.submodule_search_locations
        return alias


if not any(isinstance(finder, _RemoteCompatFinder) for finder in sys.meta_path):
    sys.meta_path.append(_RemoteCompatFinder())
