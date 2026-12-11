"""Phase L (0.1.4.0): strict skill archives (S137-12), install scope (S137-13), vision opt-in (S139-04).

Covered contracts:
- S137-12: multi-file skills ship as a tar archive; it is validated entirely in memory before
  any write (single root = id, regular files/dirs only, no symlink/hardlink/traversal/duplicates/
  hidden/secret/VCS members, structural size caps, YAML frontmatter without eval, name = id).
- S137-13: explicit `--scope project|global` and the destination printed before any write.
- S139-04: opt-in `[model] vision = true` lets `read` hand a PNG/JPEG to the model as an image
  part; the journal/transcript/checkpoint keep only the text marker, and a route without vision
  never receives an image part.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import socket
import struct
import tarfile
import zlib
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.cli import main as cli_main
from sqwidix.config import ConfigError, parse
from sqwidix.images import (
    MAX_IMAGE_BYTES,
    MAX_IMAGE_PIXELS,
    ImageRegistry,
    sniff_image,
    wire_messages,
)
from sqwidix.loop import CLEARED, run_task
from sqwidix.skills_archive import (
    FrontmatterError,
    SkillArchiveError,
    pack_skill_archive,
    parse_frontmatter,
    skill_meta,
    validate_skill_archive,
)
from sqwidix.skills_marketplace import (
    MarketplaceError,
    install_marketplace_skill,
    list_installed_skills,
    plan_marketplace_install,
    resolve_target_roots,
)
from sqwidix.skills_progressive import SkillsProgressiveIndex
from sqwidix.tui.chat_repl import ChatReplState, _handle_slash

REGISTRY = "https://skills.example.test/skills-index.json"
ARCHIVE_URL_BASE = "https://skills.example.test/skills"


# --- helpers ---------------------------------------------------------------------------

def png_bytes(width: int = 3, height: int = 2, color: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    """Настоящий минимальный PNG (IHDR+IDAT+IEND): сигнатура и размеры разбираются без Pillow."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes(color) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def jpeg_bytes(width: int = 3, height: int = 2) -> bytes:
    sof = b"\xff\xc0" + struct.pack(">H", 11) + b"\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00"
    return b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + sof + b"\xff\xd9"


def _tar(members: list[tuple[str, bytes, bytes | None]]) -> bytes:
    """Собрать tar из (path, content, type); type=None — обычный файл."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, content, kind in members:
            info = tarfile.TarInfo(name)
            if kind:
                info.type = kind
                info.linkname = content if isinstance(content, str) else content.decode("utf-8")
                archive.addfile(info)
            else:
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


MANIFEST = b"---\nname: demo\ndescription: Demo skill\n---\n# Demo\n"


def _skill_members(**extra: bytes) -> list[tuple[str, bytes, bytes | None]]:
    members: list[tuple[str, bytes, bytes | None]] = [("demo/SKILL.md", MANIFEST, None)]
    members.extend((f"demo/{name}", data, None) for name, data in extra.items())
    return members


def _skill_dir(root: Path, slug: str = "demo", description: str = "Demo skill") -> Path:
    directory = root / slug
    (directory / "references").mkdir(parents=True)
    (directory / "scripts").mkdir()
    (directory / "SKILL.md").write_text(
        f"---\nname: {slug}\ndescription: {description}\n---\n# {slug}\nинструкция\n", encoding="utf-8"
    )
    (directory / "references" / "notes.md").write_text("заметка", encoding="utf-8")
    (directory / "scripts" / "run.py").write_text("print(1)\n", encoding="utf-8")
    return directory


def _index(entries: list[dict]) -> bytes:
    return json.dumps({"version": 1, "skills": entries}, ensure_ascii=False).encode("utf-8")


def _mock_registry(monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]) -> str:
    """Подменить DNS (публичный IP) и скачивание; индекс и файлы отдаются из `files` по пути URL."""
    monkeypatch.setattr(
        "sqwidix.network_gate.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    def fake_fetch(url: str, *, max_bytes: int, timeout: float = 10.0, gate=None) -> bytes:
        for suffix, body in files.items():
            if url.endswith(suffix):
                return body[:max_bytes]
        raise MarketplaceError(f"HTTP 404: {url}")

    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", fake_fetch)
    return REGISTRY


# --- S137-12: строгий frontmatter без eval ---------------------------------------------

def test_frontmatter_strict_subset_parses_values_lists_and_blocks() -> None:
    meta = parse_frontmatter(
        "---\n"
        "name: demo\n"
        "description: Однострочное описание\n"
        'license: "MIT"\n'
        "tags: [один, 'два', \"три слова\"]\n"
        "adapted: true\n"
        "---\n"
        "# Body\n"
    )
    assert meta["name"] == "demo"
    assert meta["license"] == "MIT"
    assert meta["tags"] == ["один", "два", "три слова"]
    # никакого неявного приведения типов: всё строки
    assert meta["adapted"] == "true"

    block = parse_frontmatter(
        "---\nname: demo\ndescription: >\n  Свёрнутое\n  описание.\nlist:\n  - a\n  - b\nliteral: |\n  x\n  y\n---\n"
    )
    assert block["description"] == "Свёрнутое описание.\n"
    assert block["list"] == ["a", "b"]
    assert block["literal"] == "x\ny\n"
    # нет frontmatter — пустой словарь
    assert parse_frontmatter("# просто markdown\n") == {}


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("---\nname: !!python/object/apply:os.system ['id']\n---\n", id="python-tag"),
        pytest.param("---\nname: !eval demo\n---\n", id="custom-tag"),
        pytest.param("---\nname: &anchor demo\n---\n", id="anchor"),
        pytest.param("---\nname: demo\ndescription: *alias\n---\n", id="alias"),
        pytest.param("---\nname: demo\nmetadata:\n  author: x\n---\n", id="nested-mapping"),
        pytest.param("---\nname: demo\nname: dup\n---\n", id="duplicate-key"),
        pytest.param("---\nname: demo\ndescription: y\n...\n---\n", id="document-end"),
        pytest.param("---\nname: demo\ndescription: {a: b}\n---\n", id="flow-mapping"),
        pytest.param("---\nname: demo\ndescription: есть: двоеточие\n---\n", id="colon-plain"),
        pytest.param("---\nname: demo\ndescription: 'unclosed\n---\n", id="unclosed-quote"),
        pytest.param("---\nname: demo\ndescription: первая строка\n  продолжение\n---\n", id="multiline-plain"),
    ],
)
def test_frontmatter_rejects_unsupported_or_ambiguous_yaml(text: str) -> None:
    with pytest.raises(FrontmatterError):
        parse_frontmatter(text)


def test_archive_identity_requires_name_equal_id_and_description() -> None:
    with pytest.raises(SkillArchiveError, match="name_mismatch"):
        validate_skill_archive(_tar([("demo/SKILL.md", b"---\nname: other\ndescription: d\n---\n", None)]), "demo")
    with pytest.raises(SkillArchiveError, match="name_missing"):
        validate_skill_archive(_tar([("demo/SKILL.md", b"---\ndescription: d\n---\n", None)]), "demo")
    with pytest.raises(SkillArchiveError, match="description_missing"):
        validate_skill_archive(_tar([("demo/SKILL.md", b"---\nname: demo\n---\n", None)]), "demo")
    with pytest.raises(SkillArchiveError, match="frontmatter"):
        validate_skill_archive(
            _tar([("demo/SKILL.md", b"---\nname: !!python/object/apply:os.system\n---\n", None)]), "demo"
        )


def test_single_file_identity_checked_only_when_declared() -> None:
    assert skill_meta("# без frontmatter\n", "demo", required=False) == ("", ())
    with pytest.raises(SkillArchiveError, match="name_mismatch"):
        skill_meta("---\nname: other\n---\nx\n", "demo", required=False)
    # для архива frontmatter обязателен
    with pytest.raises(SkillArchiveError, match="name_missing"):
        skill_meta("# без frontmatter\n", "demo", required=True)


# --- S137-12: проверка и упаковка архива ------------------------------------------------

def test_pack_roundtrip_is_deterministic_and_validates(tmp_path: Path) -> None:
    directory = _skill_dir(tmp_path)
    first = pack_skill_archive(directory, "demo")
    second = pack_skill_archive(directory, "demo")
    assert first == second  # детерминированный архив
    archive = validate_skill_archive(first, "demo")
    assert archive.file_names == ("SKILL.md", "references/notes.md", "scripts/run.py")
    assert archive.description == "Demo skill"
    assert basename_names(archive) == {"SKILL.md", "notes.md", "run.py"}
    assert validate_skill_archive(gzip.compress(first), "demo").file_names == archive.file_names


def basename_names(archive) -> set[str]:
    return {rel.rsplit("/", 1)[-1] for rel in archive.files}


@pytest.mark.parametrize(
    ("members", "code"),
    [
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("other/x.txt", b"x", None)], "single_root", id="two-roots"),
        pytest.param([("demox/SKILL.md", MANIFEST, None)], "single_root", id="root-not-id"),
        pytest.param([("demo/../evil.txt", b"1", None)], "path_traversal", id="dotdot"),
        pytest.param([("/etc/passwd", b"1", None)], "path_traversal", id="absolute"),
        pytest.param([("demo//x", b"1", None)], "path_traversal", id="empty-component"),
        pytest.param([("demo/./x", b"1", None)], "path_traversal", id="dot-component"),
        pytest.param([("demo.txt", b"1", None)], "single_root", id="top-level-file"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/link", "../../etc/passwd", tarfile.SYMTYPE)], "member_type", id="symlink"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/hard", "demo/SKILL.md", tarfile.LNKTYPE)], "member_type", id="hardlink"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/pipe", "", tarfile.FIFOTYPE)], "member_type", id="fifo"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/dev", "", tarfile.CHRTYPE)], "member_type", id="device"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/SKILL.md", MANIFEST, None)], "duplicate_path", id="duplicate"),
        pytest.param([("demo/sub", b"file", None), ("demo/sub/x", b"1", None)], "path_conflict", id="file-vs-dir"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/.claude/settings.json", b"{}", None)], "path_hidden", id="hidden"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/id_rsa", b"KEY", None)], "path_forbidden", id="secret-key"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/.env", b"A=1", None)], "path_hidden", id="dotenv"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/secrets/x.txt", b"1", None)], "path_forbidden", id="secret-dir"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/.git/config", b"", None)], "path_hidden", id="git"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/harness.toml", b"x", None)], "path_forbidden", id="cli-config"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/CON.txt", b"1", None)], "path_windows", id="windows-reserved"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/a:b.txt", b"1", None)], "path_char", id="ads-colon"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/x\\y", b"1", None)], "path_char", id="backslash"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/x.", b"1", None)], "path_hidden", id="trailing-dot"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/x ", b"1", None)], "path_hidden", id="trailing-space"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/Skill.md", b"1", None)], "path_collision", id="case-collision"),
        pytest.param([("demo/other.md", b"x", None)], "skill_md_missing", id="no-skill-md"),
        pytest.param([("demo/SKILL.md", b"\xff\xfe\x00", None)], "skill_md_encoding", id="bad-utf8"),
        pytest.param([("demo/SKILL.md", MANIFEST, None), ("demo/big.bin", b"0" * (2 * 1024 * 1024 + 1), None)], "member_size", id="big-member"),
    ],
)
def test_archive_rejections(members: list[tuple[str, bytes, bytes | None]], code: str) -> None:
    with pytest.raises(SkillArchiveError) as caught:
        validate_skill_archive(_tar(members), "demo")
    assert caught.value.code == code


def test_archive_bombs_truncation_and_container_rejections() -> None:
    # Лгущий заголовок о размере (данных нет): отказ по размеру до чтения данных.
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        info = tarfile.TarInfo("demo/SKILL.md")
        info.size = len(MANIFEST)
        archive.addfile(info, io.BytesIO(MANIFEST))
        big = tarfile.TarInfo("demo/bomb.bin")
        big.size = 512 * 1024 * 1024
        buffer.write(big.tobuf(tarfile.USTAR_FORMAT, encoding="utf-8"))
        empty = tarfile.TarInfo("demo/z")
        empty.size = 0
        buffer.write(empty.tobuf(tarfile.USTAR_FORMAT, encoding="utf-8"))
    with pytest.raises(SkillArchiveError, match="member_size"):
        validate_skill_archive(gzip.compress(buffer.getvalue()), "demo")

    many = io.BytesIO()
    with tarfile.open(fileobj=many, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for index in range(300):
            info = tarfile.TarInfo(f"demo/f{index}")
            info.size = 0
            archive.addfile(info)
    with pytest.raises(SkillArchiveError, match="too_many_members"):
        validate_skill_archive(gzip.compress(many.getvalue()), "demo")

    valid = _tar(_skill_members())
    # Обрыв данных члена (заголовок обещает больше байт, чем есть) — это потеря содержимого.
    truncated = io.BytesIO()
    info = tarfile.TarInfo("demo/SKILL.md")
    info.size = len(MANIFEST)
    truncated.write(info.tobuf(tarfile.USTAR_FORMAT, encoding="utf-8"))
    truncated.write(MANIFEST[: len(MANIFEST) // 2])
    with pytest.raises(SkillArchiveError) as caught:
        validate_skill_archive(truncated.getvalue(), "demo")
    # обрыв данных — либо недобор до заявленного размера, либо сбой чтения архива: оба fail-closed
    assert caught.value.code in {"archive_truncated", "archive_broken"}
    with pytest.raises(SkillArchiveError):
        validate_skill_archive(b"not a tar at all...............", "demo")
    with pytest.raises(SkillArchiveError):
        import lzma

        validate_skill_archive(lzma.compress(valid), "demo")

    # pax path-override (обход через расширенный заголовок)
    pax = io.BytesIO()
    with tarfile.open(fileobj=pax, mode="w", format=tarfile.PAX_FORMAT) as archive:
        info = tarfile.TarInfo("demo/evil")
        info.size = 1
        info.pax_headers = {"path": "../../evil.txt"}
        archive.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(SkillArchiveError, match="path_traversal"):
        validate_skill_archive(pax.getvalue(), "demo")

    # GNU longname (тип 'L'): tarfile применяет имя к следующему члену — имя обязано пройти проверку
    longname = io.BytesIO()
    header = tarfile.TarInfo("x")
    header.type = tarfile.GNUTYPE_LONGNAME
    payload = b"../../outside/evil.txt\0"
    header.size = len(payload)
    longname.write(header.tobuf(tarfile.GNU_FORMAT, encoding="utf-8"))
    longname.write(payload + b"\0" * (512 - len(payload) % 512))
    info = tarfile.TarInfo("dummy")
    info.size = 1
    longname.write(info.tobuf(tarfile.GNU_FORMAT, encoding="utf-8"))
    longname.write(b"x" + b"\0" * 511)
    with pytest.raises(SkillArchiveError) as caught:
        validate_skill_archive(longname.getvalue(), "demo")
    assert caught.value.code == "path_traversal"


def test_pack_refuses_symlink_and_foreign_config_files(tmp_path: Path) -> None:
    directory = _skill_dir(tmp_path / "a", "evil")
    (directory / "link.md").symlink_to(directory / "SKILL.md")
    with pytest.raises(SkillArchiveError, match="source"):
        pack_skill_archive(directory, "evil")

    directory2 = _skill_dir(tmp_path / "b", "secrets")
    (directory2 / "harness.toml").write_text("x", encoding="utf-8")
    with pytest.raises(SkillArchiveError, match="path_forbidden"):
        pack_skill_archive(directory2, "secrets")


# --- S137-12: установка архива через маркетплейс ---------------------------------------

def test_install_archive_multifile_global_and_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = _skill_dir(tmp_path / "src")
    tar_bytes = pack_skill_archive(directory, "demo")
    digest = hashlib.sha256(tar_bytes).hexdigest()
    _mock_registry(
        monkeypatch,
        {
            "/skills-index.json": _index([
                {"name": "demo", "description": "Demo skill", "tags": ["demo"], "path": "demo",
                 "sha256": digest, "visibility": "public", "archive": "skills/demo.tar"},
            ]),
            "/skills/demo.tar": tar_bytes,
        },
    )
    cache = tmp_path / "cache"
    installed = install_marketplace_skill("demo", registry_url=REGISTRY, target_root=cache)
    assert installed.scope == "global"
    assert {path.name for path in installed.installed_paths} == {"SKILL.md", "notes.md", "run.py"}
    assert (installed.skill_dir / "references" / "notes.md").read_text(encoding="utf-8") == "заметка"
    assert oct((installed.skill_dir / "SKILL.md").stat().st_mode)[-3:] == "600"
    entry = list_installed_skills(cache)[0]
    assert entry["format"] == "archive" and entry["files"] == 3 and entry["sha256"] == digest
    # упакованный скилл виден обоим загрузчикам
    from sqwidix.skills_kb import SkillKnowledgeBase

    bundle = SkillKnowledgeBase.from_skilldex(installed.skill_dir.parent).context_for_task("demo skill")
    assert [item.record.name for item in bundle.loaded] == ["demo"]

    workspace = tmp_path / "project"
    (workspace / "work").mkdir(parents=True)
    project = install_marketplace_skill("demo", registry_url=REGISTRY, scope="project", workspace=workspace / "work")
    assert project.scope == "project"
    assert project.skill_dir == (workspace / "work" / ".harness" / "skills" / "demo").resolve()
    assert SkillsProgressiveIndex([project.skill_dir.parent]).names() == ["demo"]


def test_archive_reinstall_replaces_managed_dir_and_refuses_foreign(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = _skill_dir(tmp_path / "src")
    tar_bytes = pack_skill_archive(directory, "demo")
    _mock_registry(
        monkeypatch,
        {
            "/skills-index.json": _index([
                {"name": "demo", "description": "Demo skill", "tags": [], "path": "demo",
                 "sha256": hashlib.sha256(tar_bytes).hexdigest(), "visibility": "public",
                 "archive": "skills/demo.tar"},
            ]),
            "/skills/demo.tar": tar_bytes,
        },
    )
    workspace = tmp_path / "project"
    (workspace / ".harness" / "skills").mkdir(parents=True)
    installed = install_marketplace_skill("demo", registry_url=REGISTRY, scope="project", workspace=workspace)
    stale = installed.skill_dir / "STALE.txt"
    stale.write_text("старый файл прошлой версии", encoding="utf-8")
    install_marketplace_skill("demo", registry_url=REGISTRY, scope="project", workspace=workspace)
    assert not stale.exists()  # управляемый каталог заменён целиком

    foreign = tmp_path / "foreign"
    (foreign / ".harness" / "skills" / "demo").mkdir(parents=True)
    (foreign / ".harness" / "skills" / "demo" / "SKILL.md").write_text("owner edit", encoding="utf-8")
    with pytest.raises(MarketplaceError, match="не записан маркетплейсом"):
        install_marketplace_skill("demo", registry_url=REGISTRY, scope="project", workspace=foreign)

    symlinked = tmp_path / "symlinked"
    (symlinked / ".harness" / "skills").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (symlinked / ".harness" / "skills" / "demo").symlink_to(outside)
    with pytest.raises(MarketplaceError, match="symlink"):
        install_marketplace_skill("demo", registry_url=REGISTRY, scope="project", workspace=symlinked)
    assert list(outside.iterdir()) == []


def test_archive_install_requires_sha_and_safe_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = _skill_dir(tmp_path / "src")
    tar_bytes = pack_skill_archive(directory, "demo")
    entry = {"name": "demo", "description": "Demo skill", "tags": [], "path": "demo",
             "sha256": "0" * 64, "visibility": "public", "archive": "skills/demo.tar"}
    _mock_registry(monkeypatch, {"/skills-index.json": _index([entry]), "/skills/demo.tar": tar_bytes})
    with pytest.raises(MarketplaceError, match="SHA-256"):
        install_marketplace_skill("demo", registry_url=REGISTRY, target_root=tmp_path / "cache")

    for reference in ("../evil.tar", "skills/evil.zip", "https://evil.test/demo.tar", "skills/../x.tar"):
        entry_bad = dict(entry, sha256=hashlib.sha256(tar_bytes).hexdigest(), archive=reference)
        _mock_registry(monkeypatch, {"/skills-index.json": _index([entry_bad])})
        with pytest.raises(MarketplaceError):
            install_marketplace_skill("demo", registry_url=REGISTRY, target_root=tmp_path / "cache")


# --- S137-13: scope project|global и назначение до записи -------------------------------

def test_resolve_target_roots_project_scope(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    roots = dict(resolve_target_roots("all", scope="project", workspace=workspace))
    assert roots["harness"] == (workspace / ".harness" / "skills").resolve()
    assert roots["claude"] == (workspace / ".claude" / "skills").resolve()
    assert roots["codex"] == (workspace / ".codex" / "skills").resolve()
    with pytest.raises(MarketplaceError, match="workspace"):
        resolve_target_roots("harness", scope="project")
    with pytest.raises(MarketplaceError, match="scope"):
        resolve_target_roots("harness", scope="bogus", workspace=workspace)

    symlinked = tmp_path / "symlinked"
    symlinked.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (symlinked / ".harness").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(MarketplaceError, match="symlink"):
        resolve_target_roots("harness", scope="project", workspace=symlinked)


def test_cli_install_prints_destination_before_any_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_md = b"---\nname: solo\ndescription: One file\n---\n# Solo\n"
    _mock_registry(
        monkeypatch,
        {"/skills-index.json": _index([
            {"name": "solo", "description": "One file", "tags": [], "path": "solo",
             "sha256": hashlib.sha256(skill_md).hexdigest(), "visibility": "public"},
        ]),
         "/solo/SKILL.md": skill_md},
    )
    from io import StringIO

    out = StringIO()
    seen_at_write: list[str] = []
    import sqwidix.skills_marketplace as marketplace

    original = marketplace._write_index_entry

    def spy(*args, **kwargs):
        seen_at_write.append(out.getvalue())
        return original(*args, **kwargs)

    monkeypatch.setattr(marketplace, "_write_index_entry", spy)
    code = cli_main(
        ["skills", "install", "solo", "--registry", REGISTRY, "--root", str(tmp_path / "cache")],
        stdout=out,
    )
    assert code == 0
    lines = out.getvalue().splitlines()
    assert lines[0].startswith("назначение [harness] scope=global")
    assert str(tmp_path / "cache" / "solo") in lines[0]
    assert lines[1].startswith("установлен solo")
    assert seen_at_write and "назначение" in seen_at_write[0]


def test_cli_dry_run_prints_destination_without_network_or_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("--dry-run не должен ходить в сеть")

    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", forbidden)
    from io import StringIO

    out = StringIO()
    code = cli_main(
        ["skills", "install", "solo", "--scope", "project", "--workdir", str(tmp_path),
         "--registry", REGISTRY, "--dry-run"],
        stdout=out,
    )
    assert code == 0
    destination = (tmp_path / "work" / ".harness" / "skills" / "solo").resolve()
    assert str(destination) in out.getvalue()
    assert "назначение" in out.getvalue()
    assert not destination.exists()

    out_json = StringIO()
    code = cli_main(
        ["skills", "install", "solo", "--scope", "project", "--workdir", str(tmp_path),
         "--registry", REGISTRY, "--dry-run", "--json"],
        stdout=out_json,
    )
    assert code == 0
    payload = json.loads(out_json.getvalue())  # ровно один JSON-объект
    assert payload["dry_run"] is True and payload["scope"] == "project"
    assert payload["destinations"][0]["skill_dir"] == str(destination)


def test_cli_scope_project_install_and_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_md = b"---\nname: solo\ndescription: One file\n---\n# Solo\n"
    _mock_registry(
        monkeypatch,
        {"/skills-index.json": _index([
            {"name": "solo", "description": "One file", "tags": [], "path": "solo",
             "sha256": hashlib.sha256(skill_md).hexdigest(), "visibility": "public"},
        ]),
         "/solo/SKILL.md": skill_md},
    )
    config = tmp_path / "harness.toml"
    config.write_text('[workspace]\nroot = "ws"\n', encoding="utf-8")
    from io import StringIO

    out = StringIO()
    code = cli_main(
        ["skills", "install", "solo", "--scope", "project", "--workdir", str(tmp_path),
         "--config", str(config), "--registry", REGISTRY, "--json"],
        stdout=out,
    )
    assert code == 0
    payload = json.loads(out.getvalue())
    expected = (tmp_path / "ws" / ".harness" / "skills" / "solo").resolve()
    assert payload["scope"] == "project"
    assert payload["skill_file"] == str(expected / "SKILL.md")
    assert payload["destinations"][0]["skill_dir"] == str(expected)
    assert (expected / "SKILL.md").read_bytes() == skill_md

    out_list = StringIO()
    code = cli_main(
        ["skills", "list", "--scope", "project", "--workdir", str(tmp_path), "--config", str(config), "--json"],
        stdout=out_list,
    )
    assert code == 0
    listed = json.loads(out_list.getvalue())
    assert listed["scope"] == "project"
    assert [item["name"] for item in listed["skills"]] == ["solo"]

    # глобальный индекс проекта не видит
    out_global = StringIO()
    code = cli_main(["skills", "list", "--root", str(tmp_path / "cache"), "--json"], stdout=out_global)
    assert code == 0 and json.loads(out_global.getvalue())["skills"] == []


def test_cli_scope_choice_is_validated(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as caught:
        cli_main(["skills", "install", "solo", "--scope", "bogus"], stdout=io.StringIO())
    assert caught.value.code == 2


def test_tui_skills_install_prints_destination_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_md = b"---\nname: solo\ndescription: One file\n---\n# Solo\n"
    _mock_registry(
        monkeypatch,
        {"/skills-index.json": _index([
            {"name": "solo", "description": "One file", "tags": [], "path": "solo",
             "sha256": hashlib.sha256(skill_md).hexdigest(), "visibility": "public"},
        ]),
         "/solo/SKILL.md": skill_md},
    )
    monkeypatch.setattr("sqwidix.skills_marketplace.default_registry_url", lambda: REGISTRY)
    cfg = make_config(tmp_path)
    state = ChatReplState(cfg=cfg, deps=make_deps(FakeModel([]), FakeBridge())[0], client=None)  # type: ignore[arg-type]
    lines: list[str] = []
    done, code = _handle_slash(state, "/skills install solo project", lines.append)
    assert (done, code) == (False, 0)
    destination = (Path(cfg.workspace.root) / ".harness" / "skills" / "solo").resolve()
    assert lines[0].startswith("назначение [harness] scope=project")
    assert str(destination) in lines[0]
    assert any(line.startswith("скилл установлен: solo") for line in lines)
    assert (destination / "SKILL.md").exists()


# --- S139-04: опциональное изображение в контекст модели --------------------------------

def test_sniff_image_by_signature_only() -> None:
    png = sniff_image(png_bytes(3, 2))
    assert png is not None and png.kind == "PNG" and (png.width, png.height) == (3, 2)
    jpeg = sniff_image(jpeg_bytes(5, 4))
    assert jpeg is not None and jpeg.kind == "JPEG" and (jpeg.width, jpeg.height) == (5, 4)
    assert sniff_image(b"plain text, not an image") is None
    assert sniff_image(b"\x89PNG\r\n\x1a\nshort") is None


def test_vision_off_read_is_an_honest_text_note(cfg) -> None:
    workspace = Path(cfg.workspace.root)
    workspace.mkdir(parents=True)
    (workspace / "shot.png").write_bytes(png_bytes())
    model = FakeModel([act("read", path="shot.png"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "t", "s1")
    observation = model.calls[1][-1]["content"]
    assert isinstance(observation, str)
    assert "не передано в контекст" in observation and "vision" in observation
    assert "<untrusted_content" in observation
    assert "iVBOR" not in observation and "base64" not in observation


def test_vision_on_read_attaches_image_part_and_journal_stays_text(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, model={"vision": True})
    workspace = Path(cfg.workspace.root)
    workspace.mkdir(parents=True)
    (workspace / "shot.png").write_bytes(png_bytes())
    model = FakeModel([act("read", path="shot.png"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "посмотри screenshot", "s1")
    request = model.calls[1][-1]["content"]
    assert isinstance(request, list)
    assert [part["type"] for part in request] == ["text", "image_url"]
    assert request[0]["text"].startswith("[изображение img-")
    assert request[1]["image_url"]["url"].startswith("data:image/png;base64,")
    session_dir = Path(cfg.session.dir) / "s1"
    for name in ("session.jsonl", "transcript.jsonl", "checkpoint.json"):
        path = session_dir / name
        if path.exists():
            text = path.read_text(encoding="utf-8")
            assert "base64" not in text and "iVBOR" not in text, name
    # в транскрипте остаётся текстовая метка, в чекпоинте — только строки
    assert "[изображение img-" in (session_dir / "transcript.jsonl").read_text(encoding="utf-8")
    checkpoint = json.loads((session_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert {type(message.get("content")).__name__ for message in checkpoint["messages"]} == {"str"}


def test_image_offsets_and_line_params_are_rejected(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, model={"vision": True})
    workspace = Path(cfg.workspace.root)
    workspace.mkdir(parents=True)
    (workspace / "shot.png").write_bytes(png_bytes())
    model = FakeModel([act("read", path="shot.png", offset=0, limit=10), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "t", "s1")
    assert "Ошибка инструмента" in model.calls[1][-1]["content"]


def test_image_mechanical_limits_block_attachment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_config(tmp_path, model={"vision": True})
    workspace = Path(cfg.workspace.root)
    workspace.mkdir(parents=True)
    (workspace / "shot.png").write_bytes(png_bytes(3, 2))
    monkeypatch.setattr("sqwidix.images.MAX_IMAGE_BYTES", 10)
    model = FakeModel([act("read", path="shot.png"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "t", "s1")
    observation = model.calls[1][-1]["content"]
    assert isinstance(observation, str) and "не передано в контекст" in observation

    monkeypatch.setattr("sqwidix.images.MAX_IMAGE_BYTES", MAX_IMAGE_BYTES)
    monkeypatch.setattr("sqwidix.images.MAX_IMAGE_PIXELS", 2)
    model2 = FakeModel([act("read", path="shot.png"), act("finish", summary="ok")])
    deps2, _ = make_deps(model2, FakeBridge())
    run_task(cfg, deps2, "t", "s2")
    assert isinstance(model2.calls[1][-1]["content"], str)
    monkeypatch.setattr("sqwidix.images.MAX_IMAGE_PIXELS", MAX_IMAGE_PIXELS)


def test_registry_drops_changed_file_and_forged_markers(tmp_path: Path) -> None:
    image = png_bytes()
    (tmp_path / "a.png").write_bytes(image)
    info = sniff_image(image)
    assert info is not None
    registry = ImageRegistry()
    token = registry.record(tmp_path, "a.png", image, info)
    message = {"role": "user", "content": f"[изображение {token} приложено к этому сообщению: PNG]\nтекст"}
    attached = registry.attach([message])
    assert isinstance(attached[0]["content"], list)

    # файл изменился после чтения — image-часть не выдаётся
    (tmp_path / "a.png").write_bytes(png_bytes(color=(1, 2, 3)))
    changed = registry.attach([message])
    assert isinstance(changed[0]["content"], list)
    assert "недоступно" in changed[0]["content"][0]["text"]

    # метка в чужом тексте не прикладывает изображение: метка ищется только в начале user-сообщения
    forged = f'<untrusted_content source="file:x">\n[изображение {token} приложено]\n</untrusted_content>'
    assert registry.attach([{"role": "user", "content": forged}])[0]["content"] == forged
    # и неизвестная метка тоже
    unknown = "[изображение img-0000000000000000 приложено к этому сообщению: PNG]\nтекст"
    assert registry.attach([{"role": "user", "content": unknown}])[0]["content"] == unknown


def test_compaction_clears_attachment_and_registry(tmp_path: Path) -> None:
    image = png_bytes()
    (tmp_path / "a.png").write_bytes(image)
    info = sniff_image(image)
    assert info is not None
    registry = ImageRegistry()
    token = registry.record(tmp_path, "a.png", image, info)
    cleared = f"{CLEARED} [изображение {token} приложено к этому сообщению: PNG] (полный текст — transcript.jsonl)"
    messages = [{"role": "user", "content": cleared}]
    assert registry.attach(messages) is messages
    assert len(registry) == 0


def test_wire_messages_strips_images_for_non_vision_route() -> None:
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "наблюдение"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]},
        {"role": "assistant", "content": "{}"},
    ]
    stripped = wire_messages(messages, vision=False)
    assert isinstance(stripped[0]["content"], str)
    assert "наблюдение" in stripped[0]["content"] and "не передано" in stripped[0]["content"]
    assert stripped[1]["content"] == "{}"
    assert wire_messages(messages, vision=True) is messages


def test_http_model_never_sends_image_parts_to_non_vision_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqwidix.config import ModelConfig
    from sqwidix.model import HttpModel

    bodies: list[dict] = []

    def fake_open(req, timeout):
        bodies.append(json.loads(req.data))
        response = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(HttpModel, "_open", staticmethod(fake_open))
    content = [{"type": "text", "text": "наблюдение"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]
    HttpModel(ModelConfig(vision=False)).complete([{"role": "user", "content": content}])
    assert isinstance(bodies[-1]["messages"][0]["content"], str)
    HttpModel(ModelConfig(vision=True)).complete([{"role": "user", "content": content}])
    assert bodies[-1]["messages"][0]["content"] == content


def test_vision_config_is_strict_opt_in() -> None:
    assert parse({}).model.vision is False
    assert parse({"model": {"vision": True}}).model.vision is True
    assert parse({"model": {"fallback": {"base_url": "http://127.0.0.1:1/v1", "model": "x", "vision": True}}}).fallback_model.vision is True  # type: ignore[union-attr]
    with pytest.raises(ConfigError, match="vision"):
        parse({"model": {"vision": "yes"}})
    with pytest.raises(ConfigError, match="vision"):
        parse({"model": {"fallback": {"base_url": "http://127.0.0.1:1/v1", "model": "x", "vision": 1}}})
    with pytest.raises(ConfigError, match="неизвестные ключи"):
        parse({"model": {"visions": True}})
    from sqwidix.config_dump import dump_json

    assert json.loads(dump_json())["model"]["vision"] is False


def test_screenshot_still_lands_in_artifacts_with_vision_on(cfg) -> None:
    from conftest import FakeBrowser

    browser = FakeBrowser()
    model = FakeModel([act("browser_screenshot"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), browser=browser)
    run_task(cfg, deps, "t", "s1")
    shots = list((Path(cfg.session.dir) / "s1" / "artifacts").glob("screenshot-*.png"))
    assert len(shots) == 1 and shots[0].read_bytes().startswith(b"\x89PNG")
    assert "iVBOR" not in json.dumps(model.calls, ensure_ascii=False)
