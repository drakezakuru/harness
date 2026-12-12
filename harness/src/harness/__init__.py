"""Харнесс: цикл агента с встроенным JEV. Контракт — docs/КОНТРАКТ-ПОВЕДЕНИЯ.md."""

import sys
import warnings

__version__ = "0.1.4.1"

# The public shim imports this package as its implementation. Only a cold
# import through the legacy namespace should produce a deprecation warning.
if "sqwidix" not in sys.modules:
    warnings.warn("The 'harness' import is deprecated; use 'sqwidix' instead", DeprecationWarning)
