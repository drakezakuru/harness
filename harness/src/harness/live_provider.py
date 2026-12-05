"""Public live-provider parameters: the single source for endpoint and model.

Consumers: ``scripts/run-live-acceptance.sh``, ``harness/tests/test_roles_eval_benchmark.py``
and ``.github/workflows/nightly-v004.yml``. No secrets live here; the key stays in an
external mode-0600 file that only the profile path points at.
"""

from __future__ import annotations

LIVE_BASE_URL = "https://api.zakapi.tech/v1"
LIVE_MODEL = "free/deepseek/deepseek-v4.1-flash-1017:free"
