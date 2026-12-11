"""Public live-provider parameters: the single source for endpoint and model.

Consumers: ``scripts/run-live-acceptance.sh``, ``harness/tests/test_roles_eval_benchmark.py``
and ``.github/workflows/nightly.yml``. No secrets live here; the key stays in an
external mode-0600 file that only the profile path points at.

The fallback route is opt-in: a profile enables it with ``[model.fallback]`` and
its own ``key_file``, so the default install still needs exactly one key.
"""

from __future__ import annotations

LIVE_BASE_URL = "https://api.zakapi.tech/v1"
LIVE_MODEL = "opencode/deepseek-v4.1-flash-1017"

# Second approved route (DotAi). Its ``-fast`` alias is a reasoning-only model
# that returns no content, so the plain ``-1017`` alias is the one to use.
FALLBACK_BASE_URL = "https://api.samp.team/v1"
FALLBACK_MODEL = "deepseek-v4.1-flash-1017"
