"""Public namespace for the Sqwidix engine in the existing ``harness`` package.

Keep the implementation names stable for old callers, module entry points and
serialized references. Sharing a path alone would execute submodules twice;
the finder lets every alias import resolve to the canonical module object.
"""

import sys
from importlib import import_module
from importlib.util import find_spec, spec_from_loader


class _AliasLoader:
    def __init__(self, original):
        self.original = original

    def create_module(self, spec):
        # Use a temporary module so importlib cannot overwrite the original's spec.
        return None

    def exec_module(self, module):
        sys.modules[module.__name__] = import_module(self.original.name)

    def get_code(self, fullname):
        # runpy needs code (not a module object) for `python -m sqwidix.cli`.
        return self.original.loader.get_code(self.original.name)


class _AliasFinder:
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith("sqwidix."):
            return None
        original = find_spec("harness" + fullname[len("sqwidix"):])
        if original is None:
            # Do not let PathFinder load a second copy through the shared __path__.
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        alias = spec_from_loader(fullname, _AliasLoader(original), origin=original.origin)
        alias.submodule_search_locations = original.submodule_search_locations
        return alias


sys.meta_path.insert(0, _AliasFinder())
sys.modules[__name__] = import_module("harness")
