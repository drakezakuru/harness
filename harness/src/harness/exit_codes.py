"""Shared process exit status codes for local and owner-backed CLI commands."""

from collections.abc import Mapping

EXIT_OK = 0
EXIT_PARTIAL = 1       # task finished partially / failed / cancelled, check failed, apply partial
EXIT_USAGE = 2         # configuration, arguments, unknown id
EXIT_CONFLICT = 3      # stale revision / state or idempotency conflict / local diff conflicts / expired cursor
EXIT_UNAVAILABLE = 4   # network, server dependency, rate limit, unsupported by the server (no emulation)
EXIT_AUTH = 5          # 401 / 403: login required or refused
EXIT_UNKNOWN = 6       # effect of a mutation could not be established, or an unclassified failure
EXIT_INTERRUPTED = 130  # 128 + SIGINT

EXIT_CODES: Mapping[str, int] = {
    "success": EXIT_OK, "partial": EXIT_PARTIAL, "usage": EXIT_USAGE, "conflict": EXIT_CONFLICT,
    "unavailable": EXIT_UNAVAILABLE, "auth": EXIT_AUTH, "unknown": EXIT_UNKNOWN, "interrupted": EXIT_INTERRUPTED,
}
