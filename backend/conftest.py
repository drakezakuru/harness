"""Integration test bootstrap.

The task's verification command runs pytest from ``backend/`` with
``PYTHONPATH=.``.  A shared (host-installed) venv may be editable-installed
from a foreign checkout and resolve an older ``dontdo`` package there, so tests
that need ``dontdo.guards.roy_files`` fail during collection.  Prefer the
checkout-local package, exactly like the individual agent test runs did.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

for _name in [name for name in sys.modules if name == "dontdo" or name.startswith("dontdo.")]:
    sys.modules.pop(_name, None)