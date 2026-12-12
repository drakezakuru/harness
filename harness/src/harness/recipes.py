"""S134-09: declarative recipes. FILE and parameters are data, not run flags or code."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import recipe_yaml
from .actions import Action
from .atomic_write import safe_open_read_bytes
from .config import PROFILE_NAME, Config
from .execution import run_bounded
from .plugins import PLUGIN_ID_RE, PluginRegistry, check_engines, resolve_enabled
from .permissions import EVENT_RULE_ERROR, PermissionPolicy
from .port import ToolError
from .safety import contains_secret
from .secret_paths import is_secret_path, is_vcs_or_config_path
from .trust import TrustStore

_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,63}")
_SLOT = re.compile(r"{{[ \t]*([A-Za-z_][A-Za-z_0-9]{0,63})[ \t]*}}|{{|}}")
_KIND = {"skill": "skills", "command": "commands", "hook": "hooks", "mcp": "mcp",
         "plugin": "plugin", "package": "package"}
_PATH_ERROR = "recipe_path_rejected"
_CHECK_ERROR = "recipe_check_rejected"
_PARAM_ERROR = "recipe_parameter_invalid"
_LINK = "sqwidix://recipe/run?"


class RecipeError(ValueError):
    """Stable diagnostic. Never interpolate values, filenames, prompts, or process output."""

    def __init__(self, code: str = "recipe_invalid", field: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {field}" if field else code)


@dataclass(frozen=True)
class Parameter:
    name: str
    required: bool
    description: str
    default: str | None = None


@dataclass(frozen=True)
class Settings:
    model: str | None
    permission_mode: str
    max_steps: int | None
    max_seconds: int | None


@dataclass(frozen=True)
class Retry:
    max_retries: int
    timeout_s: int
    success_check: tuple[str, ...]
    on_failure: str


@dataclass(frozen=True)
class Recipe:
    title: str
    description: str
    parameters: tuple[Parameter, ...]
    extensions: tuple[str, ...]
    settings: Settings
    retry: Retry
    prompt: str
    deeplink: bool
    version: int = 1


def _fields(value: Any, names: str, field: str) -> dict:
    if not isinstance(value, dict) or value.keys() - set(names.split()):
        raise RecipeError(field=field)
    return value


def _string(value: Any, field: str, *, optional: bool = False) -> str:
    if not isinstance(value, str) or (not optional and not value.strip()) or "\x00" in value or contains_secret(value):
        raise RecipeError(field=field)
    return value


def _flag(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise RecipeError(field=field)
    return value


def _number(value: Any, field: str, lo: int, hi: int) -> int:
    if type(value) is not int or not lo <= value <= hi:
        raise RecipeError(field=field)
    return value


def _parameters(raw: Any) -> tuple[Parameter, ...]:
    if not isinstance(raw, list):
        raise RecipeError(field="parameters")
    declared = {}
    for item in raw:
        spec = _fields(item, "name required description default", "parameters")
        name = _string(spec.get("name"), "name")
        if not _NAME.fullmatch(name) or name in declared:
            raise RecipeError(_PARAM_ERROR)
        required = _flag(spec.get("required", False), "required")
        default = _parameter_default(spec.get("default")) if "default" in spec else None
        # A parameter with a default is optional by definition; `required + default`
        # is ambiguous and could silently change what the author asked for.
        if required and default is not None:
            raise RecipeError(_PARAM_ERROR)
        declared[name] = Parameter(name, required,
                                   _string(spec.get("description", ""), "description", optional=True),
                                   default)
    return tuple(declared.values())


def _parameter_default(value: Any) -> str:
    """Scalar default, rendered as text. Containers/None and secrets are rejected."""
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        text = repr(value)
    elif isinstance(value, str):
        text = value
    else:
        raise RecipeError(_PARAM_ERROR)
    if len(text) > 4096 or not text.isprintable() or contains_secret(text):
        raise RecipeError(_PARAM_ERROR)
    return text


def _extension(value: str) -> tuple[str, str]:
    kind, sep, name = value.partition(":")
    if not sep:
        name, kind = value, "plugin"
    if kind not in _KIND or not PLUGIN_ID_RE.fullmatch(name):
        raise RecipeError(field="extensions")
    return _KIND[kind], name


def _settings(raw: Any) -> Settings:
    data = _fields(raw, "model permission_mode max_steps max_seconds", "settings")
    model = _string(data["model"], "model") if "model" in data else None
    if model is not None and not PROFILE_NAME.fullmatch(model):
        raise RecipeError(field="model")
    # A file may not grant itself a more permissive mode than normal headless use.
    mode = data.get("permission_mode", "careful")
    if mode != "careful":
        raise RecipeError(field="permission_mode")
    return Settings(model, mode,
                    _number(data["max_steps"], "max_steps", 1, 500) if "max_steps" in data else None,
                    _number(data["max_seconds"], "max_seconds", 60, 86400) if "max_seconds" in data else None)


def check_argv(value: str) -> tuple[str, ...]:
    """Recognize a small grammar, not a shell. No response files or configuration switches."""
    if not isinstance(value, str) or not re.fullmatch(r"shell:[a-zA-Z0-9._/ -]+", value):
        raise RecipeError(_CHECK_ERROR)
    argv = tuple(value.removeprefix("shell:").split())
    if argv[:3] == ("python", "-m", "pytest"):
        tool, args = "pytest", argv[3:]
    elif argv and argv[0] in ("pytest", "ruff", "mypy"):
        tool, args = argv[0], argv[1:]
    else:
        raise RecipeError(_CHECK_ERROR)
    if tool == "ruff":
        if not args or args[0] != "check":
            raise RecipeError(_CHECK_ERROR)
        args = args[1:]
    flags = {"pytest": {"-q", "-v", "-x", "--quiet", "--disable-warnings"},
             "ruff": {"-q", "--quiet"}, "mypy": {"--strict", "--show-error-codes"}}
    for arg in args:
        if arg in flags[tool] or arg == ".":
            continue
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*/?", arg)
                or is_secret_path(arg) or is_vcs_or_config_path(arg)):
            raise RecipeError(_CHECK_ERROR)
    return argv


def _retry(raw: Any) -> Retry:
    data = _fields(raw, "max_retries timeout_s success_check on_failure", "retry")
    action = data.get("on_failure", "stop")
    if action not in ("stop", "continue", "retry"):
        raise RecipeError(field="on_failure")
    return Retry(_number(data.get("max_retries", 0), "max_retries", 0, 5),
                 _number(data.get("timeout_s", 300), "timeout_s", 1, 3600),
                 check_argv(data["success_check"]) if "success_check" in data else (), action)


def parse_recipe(raw: Any) -> Recipe:
    data = _fields(raw, "version title description parameters extensions settings retry prompt deeplink", "recipe")
    _number(data.get("version"), "version", 1, 1)
    parameters = _parameters(data.get("parameters", []))
    names = {p.name for p in parameters}
    prompt = _string(data.get("prompt"), "prompt")
    for slot in _SLOT.finditer(prompt):
        if slot[1] not in names:
            raise RecipeError(_PARAM_ERROR)
    extensions = data.get("extensions", [])
    if not isinstance(extensions, list):
        raise RecipeError(field="extensions")
    ids = {_extension(_string(item, "extensions"))[1] for item in extensions}
    if len(ids) != len(extensions):
        raise RecipeError(field="extensions")
    return Recipe(_string(data.get("title"), "title"),
                  _string(data.get("description", ""), "description", optional=True),
                  parameters, tuple(extensions), _settings(data.get("settings", {})),
                  _retry(data.get("retry", {})), prompt, _flag(data.get("deeplink", False), "deeplink"))


def parse_params(raw: Sequence[str]) -> dict[str, str]:
    values = {}
    for item in raw:
        name, sep, value = item.partition("=")
        if not sep or not _NAME.fullmatch(name) or name in values:
            raise RecipeError(_PARAM_ERROR)
        values[name] = value
    return values


def render(recipe: Recipe, params: Mapping[str, str]) -> str:
    declared = {p.name for p in recipe.parameters}
    if set(params) - declared or any(not isinstance(v, str) or not v.isprintable() or contains_secret(v)
                                     for v in params.values()):
        raise RecipeError(_PARAM_ERROR)
    defaults = {p.name: p.default for p in recipe.parameters if p.default is not None}
    if any(p.required and not params.get(p.name, "").strip() for p in recipe.parameters):
        raise RecipeError(_PARAM_ERROR)
    # A callback, not a replacement string: backslashes and nested placeholders stay literal.
    prompt = _SLOT.sub(lambda slot: params.get(slot[1], defaults.get(slot[1], "")), recipe.prompt)
    if not prompt.strip() or contains_secret(prompt):
        raise RecipeError(_PARAM_ERROR)
    return prompt


def validate_extensions(recipe: Recipe, registry: PluginRegistry, patterns: Sequence[str] = ()) -> None:
    enabled = resolve_enabled(registry.manifests, patterns)
    for extension in recipe.extensions:
        kind, name = _extension(extension)
        manifest = registry.get(name)
        if manifest is None or manifest.kind != kind:
            raise RecipeError("recipe_extension_missing")
        if not enabled.get(name, False):
            raise RecipeError("recipe_extension_disabled")
        if not check_engines(manifest).ok:
            raise RecipeError("recipe_extension_incompatible")


def _relative(workspace: Path, file: str, *, allow_absolute: bool = False) -> str:
    try:
        if allow_absolute:
            if Path(file).is_absolute():
                file = Path(file).relative_to(workspace.absolute()).as_posix()
            file = file.removeprefix("./")
        if (file != unicodedata.normalize("NFKC", file) or any(ch in file for ch in "\\:%")
                or not file.isprintable() or is_secret_path(file) or is_vcs_or_config_path(file)
                or contains_secret(file)):
            raise RecipeError(_PATH_ERROR)
        target = workspace
        for part in file.split("/"):
            target = target / part
            if part in ("", ".", "..") or target.is_symlink():
                raise RecipeError(_PATH_ERROR)
        return file
    except (OSError, ValueError):
        raise RecipeError(_PATH_ERROR) from None


def load_recipe(workspace: Path, file: str) -> Recipe:
    relative = _relative(workspace, file, allow_absolute=True)
    try:
        if (workspace / relative).lstat().st_size > recipe_yaml.MAX_BYTES:
            raise recipe_yaml.RecipeYamlError(1)
        data, _, _ = safe_open_read_bytes(workspace, relative, max_bytes=recipe_yaml.MAX_BYTES)
    except (OSError, ToolError):
        raise RecipeError(_PATH_ERROR) from None
    return parse_recipe(recipe_yaml.loads(data))


def _validate_link(workspace: Path, file: str, params: Mapping[str, str]) -> None:
    recipe = load_recipe(workspace, file)
    if not recipe.deeplink:
        raise RecipeError("recipe_deeplink_disabled")
    render(recipe, params)
    if any(re.search(r"password|passwd|secret|token|api_?key|cookie", name, re.I) for name in params):
        raise RecipeError(_PARAM_ERROR)


def make_deeplink(workspace: Path, file: str, params: Mapping[str, str]) -> str:
    relative = _relative(workspace, file, allow_absolute=True)
    _validate_link(workspace, relative, params)
    query = [("file", relative), *((f"param.{name}", params[name]) for name in sorted(params))]
    return _LINK + urlencode(query, safe="/")


def parse_deeplink(workspace: Path, url: str) -> tuple[str, dict[str, str]]:
    """Validate the data only. A link never dispatches run, even if it is valid."""
    if (not url.startswith(_LINK) or "#" in url or not url.isprintable()
            or re.search(r"%(?![0-9A-Fa-f]{2})", url)):
        raise RecipeError(_PATH_ERROR)
    try:
        pairs = parse_qsl(url[len(_LINK):], keep_blank_values=True, strict_parsing=True, errors="strict")
    except ValueError:
        raise RecipeError(_PATH_ERROR) from None
    fields = dict(pairs)
    if len(pairs) != len(fields) or "file" not in fields:
        raise RecipeError(_PATH_ERROR)
    relative = _relative(workspace, fields.pop("file"))
    if any(not k.startswith("param.") for k in fields):
        raise RecipeError(_PATH_ERROR)
    params = {name[6:]: value for name, value in fields.items()}
    _validate_link(workspace, relative, params)
    return relative, params


def _local_url(url: str) -> bool:
    try:
        route = urlsplit(url)
        return (route.scheme in ("http", "https") and not route.username and not route.password
                and route.hostname in ("127.0.0.1", "localhost", "::1"))
    except ValueError:
        return False


def run_config(cfg: Config, settings: Settings, *, max_steps: int | None = None,
               max_seconds: int | None = None) -> Config:
    """Only the current local headless route. Profiles assert identity; never switch or probe."""
    if (cfg.server is not None or cfg.owner is not None or cfg.notify is not None
            or (cfg.jev.mode != "off" and not _local_url(cfg.jev.url))):
        raise RecipeError("recipe_local_only")
    if settings.model and cfg.model_profiles.get(settings.model) != cfg.model:
        raise RecipeError("recipe_profile_rejected")
    for model in (cfg.model, cfg.fallback_model, cfg.editor_model, cfg.architect_model, cfg.mini_model):
        if model is None:
            continue
        if not _local_url(model.base_url) or model.input_usd_per_mtok or model.output_usd_per_mtok:
            raise RecipeError("recipe_local_only")
    if max_steps is not None:
        _number(max_steps, "max_steps", 1, 500)
    if max_seconds is not None:
        _number(max_seconds, "max_seconds", 60, 86400)

    def strictest(*values):
        return min((value for value in values if value is not None), default=None)

    limits = replace(cfg.limits, steps=strictest(cfg.limits.steps, max_steps, settings.max_steps),
                     seconds=strictest(cfg.limits.seconds, max_seconds, settings.max_seconds))
    # A prompt must not switch to another profile.
    return replace(cfg, limits=limits, model_profiles={})


def _authorize_check(cfg: Config, workspace: Path, argv: tuple[str, ...]) -> None:
    if check_argv("shell:" + " ".join(argv)) != argv or argv not in cfg.verification.allowlist.values():
        raise RecipeError(_CHECK_ERROR)
    policy = PermissionPolicy.from_config(cfg, workspace=workspace)
    decision = policy.decide(Action("verify_run", {"tool": argv[0]}), workspace)
    if decision.effect in ("deny", "ask") or any(event["event"] == EVENT_RULE_ERROR for event in policy.events):
        raise RecipeError("recipe_permission_required")
    start = {"python": 3, "ruff": 2}.get(argv[0], 1)
    for arg in argv[start:]:
        if not arg.startswith("-") and arg != ".":
            _relative(workspace, arg.rstrip("/"))


def _local_check(workspace: Path, argv: tuple[str, ...], timeout: int) -> int:
    """Only an already approved vector. No inherited provider env, shell, or local executable."""
    binary = shutil.which(argv[0])
    if (not binary or not Path(binary).is_absolute() or Path(binary).is_relative_to(workspace.resolve())
            or Path(binary).resolve().is_relative_to(workspace.resolve())):
        raise RecipeError(_CHECK_ERROR)
    env = {"PATH": os.defpath, "PYTHONSAFEPATH": "1", "PYTHONNOUSERSITE": "1",
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    return run_bounded([binary, *argv[1:]], cwd=workspace, timeout=timeout, env=env, text=False).returncode


def run_recipe(recipe: Recipe, params: Mapping[str, str], cfg: Config, *,
               registry: PluginRegistry, patterns: Sequence[str] = (),
               runner: Callable[[str, Config], int],
               emit: Callable[[dict[str, Any]], None],
               check: Callable[[Path, tuple[str, ...], int], int] = _local_check,
               max_steps: int | None = None, max_seconds: int | None = None) -> int:
    """Only a failed check may retry; recheck trust before each execution boundary."""
    validate_extensions(recipe, registry, patterns)
    prompt = render(recipe, params)
    config = run_config(cfg, recipe.settings, max_steps=max_steps, max_seconds=max_seconds)
    workspace = Path(config.workspace.root)
    retry = recipe.retry
    argv = retry.success_check
    store = TrustStore()
    if not workspace.is_dir() or not store.is_trusted(workspace):
        raise RecipeError("recipe_permission_required")
    if argv:
        _authorize_check(config, workspace, argv)
    emit({"type": "recipe_started"})
    status = "failed"
    exit_code = 1
    attempt = 0
    try:
        for attempt in range(1, retry.max_retries + 2):
            if not store.is_trusted(workspace):
                raise RecipeError("recipe_permission_required")
            exit_code = runner(prompt, config)
            if exit_code:
                # Do not turn denials, interruption or infrastructure failures into success.
                status = "run_failed"
                break
            if not argv:
                status = "passed"
                break
            exit_code = 1
            try:
                if not store.is_trusted(workspace):
                    raise RecipeError("recipe_permission_required")
                _authorize_check(config, workspace, argv)
                result = check(workspace, argv, retry.timeout_s)
            except subprocess.TimeoutExpired:
                status = "check_timeout"
            except OSError:
                status = "check_unavailable"
                break
            else:
                if result == 0:
                    status, exit_code = "passed", 0
                    break
                if result != 1:
                    status = "check_error"
                    break
                status = "check_failed"
                if retry.on_failure == "continue":
                    status, exit_code = "continued_after_failure", 0
                    break
            if retry.on_failure != "retry" or attempt > retry.max_retries:
                break
            emit({"type": "recipe_retry", "attempt": attempt + 1, "reason": status})
        return exit_code
    finally:
        emit({"type": "recipe_finished", "attempts": attempt, "status": status, "exit_code": exit_code})
