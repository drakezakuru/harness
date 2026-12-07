"""Local review command: file inputs and outputs, no server configuration."""

import json
import os
import tempfile
from argparse import Namespace
from pathlib import Path
from typing import TextIO

from harness.client_session import EXIT_OK, EXIT_USAGE
from harness.review import CLIENT_IDS, ReviewError, ReviewFlow, canonical_json


def _export_code(path: Path, code: str) -> None:
    expected = code.encode("utf-8")
    try:
        existing = path.read_bytes()
    except FileNotFoundError:
        existing = None
    if existing != expected:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-review-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(expected)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def run_review(args: Namespace, stdout: TextIO, stderr: TextIO) -> int:
    flow = ReviewFlow(args.state_dir)
    client = getattr(args, "client", None)
    result_code = None
    try:
        if args.review_cmd == "start":
            code = Path(args.code_file).read_bytes().decode("utf-8")
            flow.start(args.review_id, code)
        elif args.review_cmd == "feedback":
            if not client:
                raise ReviewError("для feedback укажите --client")
            raw = json.loads(Path(args.items_file).read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                raise ReviewError("файл отзыва должен содержать список items")
            flow.feedback(args.review_id, client, items, key=args.key)
        elif args.review_cmd == "integrate":
            flow.integrate(args.review_id)
            result_code = flow.final_code(args.review_id)
            if args.output:
                _export_code(Path(args.output), result_code)
        elif args.review_cmd != "show":
            raise ReviewError(f"неизвестная команда review: {args.review_cmd}")
        view = flow.client_view(args.review_id, client) if client else flow.public_view(args.review_id)
    except (ReviewError, OSError, ValueError) as exc:
        print(f"ошибка review: {exc}", file=stderr)
        if args.json:
            print(canonical_json({"type": "error", "message": str(exc), "code": type(exc).__name__}), file=stdout)
        return EXIT_USAGE

    prefix = f"review {view['review_id']}: {view['status']}"
    if args.json:
        print(canonical_json(view), file=stdout)
    elif args.review_cmd in ("start", "feedback"):
        print(f"{prefix}, отзывов={len(view['feedbacks'])}/{len(CLIENT_IDS)}", file=stdout)
    else:
        integration = view["integration"] or {"applied": [], "conflicts": []}
        print(f"{prefix}, revision={view['revision']}, применено={len(integration['applied'])}, "
              f"конфликтов={len(integration['conflicts'])}", file=stdout)
        if result_code is not None and not args.output:
            print(result_code, file=stdout)
    return EXIT_OK
