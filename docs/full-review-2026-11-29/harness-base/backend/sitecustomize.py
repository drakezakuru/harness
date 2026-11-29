"""Integration bootstrap: prefer the checkout-local ``dontdo`` package.

A shared (host-installed) virtualenv may be editable-installed from a foreign
checkout.  Its ``dontdo`` package can predate ``dontdo.guards.roy_files``, while
the checkout in this repository contains the current guards.  Put the checkout
root first on ``sys.path`` and drop a ``dontdo`` already imported from the
foreign path.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

for _name in [name for name in sys.modules if name == "dontdo" or name.startswith("dontdo.")]:
    sys.modules.pop(_name, None)