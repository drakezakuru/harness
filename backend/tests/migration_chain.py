"""Форма цепочки миграций Alembic без привязки к номеру головы.

Тесты не должны падать от того, что добавилась новая миграция. Проверяем инварианты
(один корень, одна голова, монотонный линейный порядок) и наличие нужных промежуточных
звеньев; конкретный номер последней миграции нигде не фиксируется.
"""

from __future__ import annotations

import ast
from pathlib import Path

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"

Migration = dict[str, str | None]


def read(directory: Path = VERSIONS) -> dict[str, Migration]:
    """{имя файла: {"revision": ..., "down_revision": ...}} по литеральным присваиваниям модуля."""
    found: dict[str, Migration] = {}
    for path in sorted(directory.glob("*.py")):
        if path.name == "__init__.py":
            continue
        names: Migration = {"revision": None, "down_revision": None}
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in ("revision", "down_revision")
            ):
                # Слияние (кортеж родителей) не должно читаться как корень: цепочка обязана остаться линейной.
                assert isinstance(node.value, ast.Constant), (
                    f"{path.name}: {node.targets[0].id} задан не литералом — цепочка не линейна"
                )
                names[node.targets[0].id] = node.value.value
        assert names["revision"], f"{path.name}: нет литерального revision"
        found[path.name] = names
    return found


def single_head(migrations: dict[str, Migration]) -> str:
    """Единственная голова цепочки. Возвращает её номер, но тесты на него не опираются."""
    revisions = [item["revision"] for item in migrations.values()]
    assert len(revisions) == len(set(revisions)), "у каждого файла миграции свой revision"
    downs = [item["down_revision"] for item in migrations.values() if item.get("down_revision")]
    assert len(downs) == len(set(downs)), "две ревизии наследуют одну и ту же ревизию"
    heads = set(revisions) - set(downs)
    assert len(heads) == 1, heads
    return heads.pop()


def linear_order(migrations: dict[str, Migration]) -> list[str]:
    """Ревизии от корня к голове; падает на развилке, обрыве или выпавшем файле."""
    parents = {item["revision"]: item.get("down_revision") for item in migrations.values()}
    roots = [revision for revision, parent in parents.items() if parent is None]
    assert len(roots) == 1, f"корень цепочки не один: {roots}"
    order = [roots[0]]
    while children := [revision for revision, parent in parents.items() if parent == order[-1]]:
        assert len(children) == 1, f"{order[-1]} имеет несколько наследников: {children}"
        order.append(children[0])
    assert len(order) == len(parents), f"вне цепочки: {sorted(set(parents) - set(order))}"
    assert order == sorted(order), "down_revision должен быть непосредственно предыдущей ревизией"
    return order


def assert_links(migrations: dict[str, Migration], *links: tuple[str, str, str | None]) -> None:
    """Ожидаемые промежуточные звенья: (файл, revision, down_revision). Головой они быть не обязаны."""
    for name, revision, previous in links:
        assert migrations[name] == {"revision": revision, "down_revision": previous}, name
        assert Path(name).stem.startswith(revision), f"{name}: имя файла не начинается с {revision}"
