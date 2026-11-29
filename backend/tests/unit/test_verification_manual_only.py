"""К7: сверка моделей запускается только командой владельца — ни по расписанию, ни при добавлении ключа, ни при старте (→ ЗАПРЕТЫ A19, B43; нумерация 2026-10-15)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "swarmdeck"
ENTRY = re.compile(r"verification\.(create_request|execute_request)\b|from swarmdeck\.services\.verification import .*(create_request|execute_request)")


def test_only_the_owner_command_route_can_start_a_verification():
    callers = {
        str(path.relative_to(ROOT))
        for path in ROOT.rglob("*.py")
        if path != ROOT / "services" / "verification.py" and ENTRY.search(path.read_text(encoding="utf-8"))
    }
    assert callers == {"api/routes/verify.py"}


def test_the_route_is_owner_only_and_no_scheduler_or_boot_code_imports_the_service():
    route = (ROOT / "api" / "routes" / "verify.py").read_text(encoding="utf-8")
    assert route.count("owner_of(auth)") >= 3 and 'command_kind="verify.run"' in route
    importers = {
        str(path.relative_to(ROOT))
        for path in ROOT.rglob("*.py")
        if path != ROOT / "services" / "verification.py"
        and re.search(r"from swarmdeck\.services import [^\n]*\bverification\b|import swarmdeck\.services\.verification|services\.verification import", path.read_text(encoding="utf-8"))
    }
    # app.py при старте только помечает оборванные сверки `failed` (`fail_interrupted`), запуска нет
    assert importers == {"api/routes/verify.py", "api/app.py"}
