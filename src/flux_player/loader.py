"""Cartridge discovery, loading (YAML & Python), normalization, and YAML export."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import inspect
import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml

from flux_player.models import (
    Cartridge,
    ConstantSpec,
    FailurePolicy,
    GuardKind,
    GuardSpec,
    HookSpec,
    StateConfig,
    SubcartridgeSpec,
    TransitionConfig,
    WorkerSpec,
)

DEFAULT_CANDIDATES = (
    "cartridge.yaml",
    "cartridge.yml",
    "flux.yaml",
    "flux.yml",
    "cartridge.py",
)

VALID_GUARD_KINDS: frozenset[str] = frozenset(
    {
        "command",
        "file_exists",
        "file_contains",
        "file_not_contains",
        "json_valid",
        "yaml_valid",
        "data_has",
        "callable",
    }
)


class CartridgeLoadError(ValueError):
    """Raised when a cartridge cannot be parsed into a valid Cartridge model."""


def _session_candidates(search_root: Path, state_file: Path | None = None) -> list[Path]:
    candidates: list[Path] = []
    if state_file is not None:
        candidates.append(state_file)
    env_override = os.environ.get("FLUX_STATE_FILE")
    if env_override:
        candidates.append(Path(env_override).expanduser().resolve())
    candidates.append(search_root / ".flux" / "state.json")
    return candidates


def _bound_cartridge_from_session(search_root: Path, state_file: Path | None = None) -> Path | None:
    """Inspect active `.flux/state.json` for a bound `cartridge_path` when local files are absent."""
    for sf in _session_candidates(search_root, state_file):
        if not sf.is_file():
            continue
        try:
            raw = json.loads(sf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict) and raw.get("cartridge_path"):
            bound = Path(str(raw["cartridge_path"])).expanduser()
            resolved = bound if bound.is_absolute() else (search_root / bound)
            if resolved.is_file():
                return resolved.resolve()
    return None


def bound_constants_from_session(
    search_root: Path, state_file: Path | None = None
) -> dict[str, Any]:
    """Read immutable `constants` bound in an active `.flux/state.json` session."""
    for sf in _session_candidates(search_root, state_file):
        if not sf.is_file():
            continue
        try:
            raw = json.loads(sf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict) and isinstance(raw.get("constants"), dict):
            return copy.deepcopy(raw["constants"])
    return {}


def _parse_constant_specs(raw_specs: Any) -> dict[str, ConstantSpec]:
    if raw_specs is None:
        return {}
    if not isinstance(raw_specs, dict):
        raise CartridgeLoadError(
            f"`constants` declaration must be a mapping, got {type(raw_specs).__name__}."
        )
    specs: dict[str, ConstantSpec] = {}
    for key, val in raw_specs.items():
        name = str(key).strip()
        if not name:
            raise CartridgeLoadError("`constants` cannot contain an empty key.")
        if isinstance(val, ConstantSpec):
            specs[name] = val
        elif isinstance(val, dict) and (
            "default" in val or "description" in val or "choices" in val
        ):
            choices_raw = val.get("choices") or []
            if not isinstance(choices_raw, (list, tuple)):
                raise CartridgeLoadError(f"`constants.{name}.choices` must be a list.")
            specs[name] = ConstantSpec(
                name=name,
                default=copy.deepcopy(val.get("default")),
                description=str(val.get("description", "")),
                choices=list(choices_raw),
            )
        else:
            specs[name] = ConstantSpec(name=name, default=copy.deepcopy(val))
    return specs


def _coerce_constant_type(val: Any, default: Any) -> Any:
    if isinstance(default, bool) and isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    if isinstance(default, int) and not isinstance(default, bool) and isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError:
            return val
    if isinstance(default, float) and isinstance(val, str):
        try:
            return float(val.strip())
        except ValueError:
            return val
    return val


def _resolve_constants(
    specs: dict[str, ConstantSpec],
    provided: dict[str, Any] | None,
    strict_declared: bool = True,
) -> dict[str, Any]:
    effective = {name: copy.deepcopy(spec.default) for name, spec in specs.items()}
    for raw_k, raw_v in (provided or {}).items():
        key = str(raw_k).strip()
        if specs and strict_declared and key not in specs:
            allowed = ", ".join(sorted(specs))
            raise CartridgeLoadError(
                f"Unknown cartridge constant '{key}'. Declared constants: {allowed}."
            )
        spec = specs.get(key)
        coerced = _coerce_constant_type(raw_v, spec.default) if spec is not None else raw_v
        if spec is not None and spec.choices and coerced not in spec.choices:
            raise CartridgeLoadError(
                f"Invalid value {coerced!r} for constant '{key}' (allowed choices: {spec.choices})."
            )
        effective[key] = copy.deepcopy(coerced)
    return effective


def _condition_matches(cond: Any, constants: dict[str, Any], location: str) -> bool:
    if not isinstance(cond, dict):
        raise CartridgeLoadError(f"Constant condition on {location} must be a mapping.")
    for key, expected in cond.items():
        actual = constants.get(str(key))
        if isinstance(expected, (list, tuple, set)):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    return True


def _matches_constant_predicates(
    raw_obj: dict[str, Any],
    constants: dict[str, Any],
    location: str,
) -> bool:
    if_cond = raw_obj.get("if_constant") if "if_constant" in raw_obj else raw_obj.get("when_constant")
    if if_cond is not None and not _condition_matches(if_cond, constants, location):
        return False
    unless_cond = raw_obj.get("unless_constant")
    return not (unless_cond is not None and _condition_matches(unless_cond, constants, location))


def resolve_cartridge_path(
    path: str | Path | None = None,
    base_dir: Path | None = None,
    state_file: Path | None = None,
) -> Path:
    """Resolve a cartridge path against base_dir (falling back to session-bound cartridge_path)."""
    search_root = (base_dir or Path.cwd()).resolve()

    if path is None:
        for candidate in DEFAULT_CANDIDATES:
            candidate_path = search_root / candidate
            if candidate_path.is_file():
                return candidate_path.resolve()
        bound = _bound_cartridge_from_session(search_root, state_file=state_file)
        if bound is not None:
            return bound
        raise FileNotFoundError(
            f"Could not find a cartridge file ({', '.join(DEFAULT_CANDIDATES)}) in {search_root}."
        )

    raw_path = Path(path).expanduser()
    resolved = raw_path if raw_path.is_absolute() else (search_root / raw_path)

    if resolved.is_dir():
        for candidate in DEFAULT_CANDIDATES:
            candidate_path = resolved / candidate
            if candidate_path.is_file():
                return candidate_path.resolve()
        bound = _bound_cartridge_from_session(resolved.resolve(), state_file=state_file)
        if bound is not None:
            return bound
        raise FileNotFoundError(f"No cartridge file found inside directory {resolved}.")

    if resolved.is_file():
        return resolved.resolve()

    if not resolved.suffix:
        for ext in (".yaml", ".yml", ".py"):
            with_ext = resolved.with_suffix(ext)
            if with_ext.is_file():
                return with_ext.resolve()

    raise FileNotFoundError(f"Cartridge file not found: {resolved}")


def read_raw_yaml(path: Path) -> Any:
    """Safely parse a YAML cartridge file."""
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _load_python_module_raw(
    path: Path,
    constants: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, ConstantSpec]]:
    """Import a Python cartridge module in isolation, invoking `build_cartridge(constants)` if present."""
    resolved = path.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    module_name = f"_flux_cartridge_{resolved.stem}_{digest}"

    spec = importlib.util.spec_from_file_location(module_name, resolved)
    if spec is None or spec.loader is None:
        raise CartridgeLoadError(f"Unable to create Python module spec for {resolved}")

    module = importlib.util.module_from_spec(spec)

    pkg_root = resolved.parent
    while (pkg_root / "__init__.py").is_file() and pkg_root.parent != pkg_root:
        pkg_root = pkg_root.parent

    candidate_dirs = [str(resolved.parent), str(pkg_root), str(Path.cwd().resolve())]
    added_paths: list[str] = []
    for extra in candidate_dirs:
        if extra not in sys.path:
            sys.path.insert(0, extra)
            added_paths.append(extra)

    try:
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(module_name, None)
        for extra in added_paths:
            if extra in sys.path:
                sys.path.remove(extra)

    raw_mod_consts = getattr(module, "CONSTANTS", getattr(module, "cartridge_constants", None))
    mod_specs = _parse_constant_specs(raw_mod_consts)

    builder = getattr(module, "build_cartridge", None)
    if callable(builder):
        eff = _resolve_constants(mod_specs, constants, strict_declared=bool(mod_specs))
        sig = inspect.signature(builder)
        built = builder() if not sig.parameters else builder(copy.deepcopy(eff))
        return built, mod_specs

    if not hasattr(module, "cartridge"):
        raise CartridgeLoadError(
            f"Python cartridge {resolved} must define `cartridge` or `build_cartridge(constants)`."
        )
    cart_attr = module.cartridge
    if callable(cart_attr):
        eff = _resolve_constants(mod_specs, constants, strict_declared=bool(mod_specs))
        sig = inspect.signature(cart_attr)
        built = cart_attr() if not sig.parameters else cart_attr(copy.deepcopy(eff))
        return built, mod_specs
    return cart_attr, mod_specs


def read_raw_python(path: Path, constants: dict[str, Any] | None = None) -> Any:
    """Import a Python cartridge module in isolation without sys.modules collisions."""
    raw, _ = _load_python_module_raw(path, constants=constants)
    return raw


def _as_str_list(raw_val: Any) -> list[str]:
    if raw_val is None:
        return []
    if isinstance(raw_val, str):
        return [raw_val]
    if isinstance(raw_val, list):
        return [str(item) for item in raw_val]
    raise CartridgeLoadError(f"Expected string or list of strings, got {type(raw_val).__name__}")


def _parse_guard(raw: Any, index: int = 0) -> GuardSpec:
    """Parse a GuardSpec from string shorthand, callable, or dict."""
    if isinstance(raw, GuardSpec):
        return raw

    if isinstance(raw, str):
        return GuardSpec(
            kind="command",
            name=f"command[{index}]: {raw}",
            command=raw,
        )

    if callable(raw):
        fn_name = getattr(raw, "__name__", f"callable_{index}")
        return GuardSpec(
            kind="callable",
            name=fn_name,
            func=raw,
        )

    if not isinstance(raw, dict):
        raise CartridgeLoadError(
            f"Invalid guard specification at index {index}: expected str, dict, or callable, got {type(raw).__name__}"
        )

    raw_kind = raw.get("type") or raw.get("kind")
    if raw_kind is None:
        if "command" in raw or "run" in raw:
            raw_kind = "command"
        elif "func" in raw and callable(raw.get("func")):
            raw_kind = "callable"
        elif "contains" in raw:
            raw_kind = "file_contains"
        elif "not_contains" in raw:
            raw_kind = "file_not_contains"
        elif "required_keys" in raw and "path" not in raw and "paths" not in raw:
            raw_kind = "data_has"
        elif "path" in raw or "paths" in raw:
            raw_kind = "file_exists"
        else:
            raise CartridgeLoadError(
                f"Guard at index {index} must specify `type` (one of {sorted(VALID_GUARD_KINDS)}) or `command`."
            )

    if raw_kind not in VALID_GUARD_KINDS:
        raise CartridgeLoadError(
            f"Unknown guard type '{raw_kind}' at index {index}. Valid types: {sorted(VALID_GUARD_KINDS)}"
        )

    kind: GuardKind = raw_kind  # type: ignore[assignment]
    command = raw.get("command") or raw.get("run")

    paths: list[str] = []
    if "paths" in raw and isinstance(raw["paths"], list):
        paths = [str(p) for p in raw["paths"]]
    elif "path" in raw and raw["path"] is not None:
        paths = _as_str_list(raw["path"])

    pattern = raw.get("pattern")
    if pattern is None and "contains" in raw:
        pattern = str(raw["contains"])
    elif pattern is None and "not_contains" in raw:
        pattern = str(raw["not_contains"])

    required_keys = _as_str_list(raw.get("required_keys") or raw.get("keys"))
    expected_values = dict(raw.get("expected_values") or raw.get("equals") or {})
    func = raw.get("func")
    newer_than = _as_str_list(raw.get("newer_than"))
    modified_since_entry = bool(raw.get("modified_since_state_entry", raw.get("fresh", False)))

    default_name = raw.get("name") or (
        f"command: {command}"
        if kind == "command" and command
        else f"{kind}({', '.join(paths or required_keys)})"
        if (paths or required_keys)
        else kind
    )

    return GuardSpec(
        kind=kind,
        name=str(default_name),
        command=str(command) if command is not None else None,
        cwd=str(raw["cwd"]) if raw.get("cwd") is not None else None,
        timeout=float(raw.get("timeout", 60.0)),
        expect_exit_code=int(raw.get("expect_exit_code", 0)),
        paths=paths,
        non_empty=bool(raw.get("non_empty", False)),
        pattern=str(pattern) if pattern is not None else None,
        regex=bool(raw.get("regex", False)),
        required_keys=required_keys,
        expected_values=expected_values,
        func=func if callable(func) else None,
        fail_message=str(raw["fail_message"]) if raw.get("fail_message") is not None else None,
        newer_than=newer_than,
        modified_since_state_entry=modified_since_entry,
    )


def _parse_hook_list(raw_hooks: Any, label: str, state_name: str) -> list[HookSpec]:
    if raw_hooks is None:
        return []
    items = raw_hooks if isinstance(raw_hooks, list) else [raw_hooks]
    parsed: list[HookSpec] = []
    for idx, item in enumerate(items):
        if isinstance(item, HookSpec):
            parsed.append(item)
        elif callable(item):
            fn_name = getattr(item, "__name__", f"{label}_{idx}")
            parsed.append(HookSpec(name=fn_name, func=item))
        elif isinstance(item, str):
            parsed.append(HookSpec(name=f"{label}[{idx}]: {item}", command=item))
        elif isinstance(item, dict):
            cmd = item.get("command") or item.get("run")
            fn = item.get("func")
            if cmd is None and not callable(fn):
                raise CartridgeLoadError(
                    f"Hook `{label}[{idx}]` in state '{state_name}' must specify `command`/`run` or callable `func`."
                )
            parsed.append(
                HookSpec(
                    name=str(item.get("name") or (f"{label}: {cmd}" if cmd else getattr(fn, "__name__", label))),
                    command=str(cmd) if cmd is not None else None,
                    cwd=str(item["cwd"]) if item.get("cwd") is not None else None,
                    timeout=float(item.get("timeout", 60.0)),
                    parse_json_data=bool(item.get("parse_json_data", item.get("set_data_from_json", False))),
                    func=fn if callable(fn) else None,
                )
            )
        else:
            raise CartridgeLoadError(
                f"Invalid hook `{label}[{idx}]` in state '{state_name}': expected str, dict, or callable."
            )
    return parsed


def _parse_subcartridge(raw: Any, state_name: str) -> SubcartridgeSpec | None:
    if raw is None:
        return None
    if isinstance(raw, SubcartridgeSpec):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            raise CartridgeLoadError(f"`subcartridge` path in state '{state_name}' cannot be empty.")
        return SubcartridgeSpec(path=raw.strip())
    if isinstance(raw, dict):
        sub_path = raw.get("path") or raw.get("cartridge")
        if not sub_path or not str(sub_path).strip():
            raise CartridgeLoadError(f"`subcartridge` in state '{state_name}' requires a non-empty `path`.")
        data_in = raw.get("data_in") or {}
        if not isinstance(data_in, dict):
            raise CartridgeLoadError(f"`subcartridge.data_in` in state '{state_name}' must be a mapping.")
        sub_consts = raw.get("constants") or {}
        if not isinstance(sub_consts, dict):
            raise CartridgeLoadError(f"`subcartridge.constants` in state '{state_name}' must be a mapping.")
        data_out = _as_str_list(raw.get("data_out"))
        return SubcartridgeSpec(
            path=str(sub_path).strip(),
            state_file=str(raw["state_file"]).strip() if raw.get("state_file") else None,
            data_in=dict(data_in),
            data_out=data_out,
            constants=dict(sub_consts),
            inherit_constants=bool(raw.get("inherit_constants", True)),
            inherit_data=bool(raw.get("inherit_data", True)),
            reset_on_enter=bool(raw.get("reset_on_enter", True)),
        )
    raise CartridgeLoadError(
        f"`subcartridge` in state '{state_name}' must be a path string or mapping, got {type(raw).__name__}."
    )


def _normalize_provider_name(raw_prov: Any) -> str | None:
    if raw_prov is None:
        return None
    low = str(raw_prov).strip().lower()
    if not low:
        return None
    if low == "claude":
        return "anthropic"
    if low == "google":
        return "gemini"
    return low


def _parse_models_map(raw_map: Any, location: str) -> dict[str, str]:
    if raw_map is None:
        return {}
    if not isinstance(raw_map, dict):
        raise CartridgeLoadError(f"`models` on {location} must be a mapping of provider -> model.")
    parsed: dict[str, str] = {}
    for k, v in raw_map.items():
        pk = _normalize_provider_name(k)
        mv = str(v).strip() if v is not None else ""
        if pk and mv:
            parsed[pk] = mv
    return parsed


def _parse_provider_models(raw_pm: Any) -> dict[str, dict[str, str]]:
    if raw_pm is None:
        return {}
    if not isinstance(raw_pm, dict):
        raise CartridgeLoadError("`provider_models` must be a mapping of provider -> {tier_or_model: model_name}.")
    out: dict[str, dict[str, str]] = {}
    for prov_k, mapping in raw_pm.items():
        pk = _normalize_provider_name(prov_k)
        if not pk:
            continue
        if not isinstance(mapping, dict):
            raise CartridgeLoadError(f"`provider_models.{prov_k}` must be a mapping.")
        out[pk] = {str(mk).strip(): str(mv).strip() for mk, mv in mapping.items() if str(mk).strip() and str(mv).strip()}
    return out


def _parse_worker(
    raw: Any,
    fallback_model: str | None,
    fallback_provider: str | None,
    fallback_models: dict[str, str] | None,
    state_name: str,
) -> WorkerSpec | None:
    if raw is None:
        return None
    if isinstance(raw, WorkerSpec):
        return raw
    if not isinstance(raw, dict):
        raise CartridgeLoadError(f"`worker`/`dispatch` in state '{state_name}' must be a mapping.")
    max_turns = raw.get("max_turns")
    max_parallel = raw.get("max_parallel")
    w_models = _parse_models_map(raw.get("models"), f"state '{state_name}' worker")
    merged_models = {**(fallback_models or {}), **w_models}
    eff_prov = _normalize_provider_name(raw.get("provider")) or fallback_provider
    if eff_prov and eff_prov in merged_models:
        eff_model: str | None = merged_models[eff_prov]
    else:
        eff_model = str(raw["model"]) if raw.get("model") is not None else fallback_model
    return WorkerSpec(
        provider=eff_prov,
        model=eff_model,
        models=merged_models,
        stateless=bool(raw.get("stateless", False)),
        max_turns=int(max_turns) if max_turns is not None else None,
        max_parallel=int(max_parallel) if max_parallel is not None else None,
        context_files=_as_str_list(raw.get("context_files") or raw.get("files_in")),
        disallowed_globs=_as_str_list(raw.get("disallowed_globs") or raw.get("forbidden_globs")),
    )


def _parse_failure_policy(raw: dict[str, Any], default_on_fail: str = ".SELF") -> FailurePolicy:
    """Extract FailurePolicy fields from a state or transition dict."""
    nested = raw.get("failure_policy")
    source = nested if isinstance(nested, dict) else raw

    on_fail_raw = source.get("on_fail", default_on_fail)
    if isinstance(on_fail_raw, dict):
        target = str(on_fail_raw.get("target", default_on_fail))
        fail_prompt = on_fail_raw.get("prompt") or on_fail_raw.get("fail_prompt")
        max_retries = on_fail_raw.get("max_retries", source.get("max_retries"))
        on_max_retries = on_fail_raw.get("on_max_retries", source.get("on_max_retries"))
        max_retries_prompt = on_fail_raw.get(
            "max_retries_prompt", source.get("max_retries_prompt")
        )
    else:
        target = str(on_fail_raw)
        fail_prompt = source.get("fail_prompt")
        max_retries = source.get("max_retries")
        on_max_retries = source.get("on_max_retries")
        max_retries_prompt = source.get("max_retries_prompt")

    return FailurePolicy(
        on_fail=target,
        fail_prompt=fail_prompt,
        max_retries=int(max_retries) if max_retries is not None else None,
        on_max_retries=str(on_max_retries) if on_max_retries is not None else None,
        max_retries_prompt=max_retries_prompt,
    )


def _has_explicit_failure_policy(raw: dict[str, Any]) -> bool:
    keys = {"failure_policy", "on_fail", "fail_prompt", "max_retries", "on_max_retries", "max_retries_prompt"}
    return any(k in raw for k in keys)


def _parse_transition(raw: Any, state_name: str, index: int) -> TransitionConfig:
    if not isinstance(raw, dict):
        raise CartridgeLoadError(
            f"Transition #{index} in state '{state_name}' must be a mapping, got {type(raw).__name__}"
        )
    if "target" not in raw or not raw["target"]:
        raise CartridgeLoadError(f"Transition #{index} in state '{state_name}' is missing `target`.")

    target = str(raw["target"])
    when = raw.get("when")
    if when is None and "if_the_user" in raw:
        when = f"If the user {raw['if_the_user']}"
    elif when is None:
        when = ""

    raw_guards = raw.get("guards") or []
    if not isinstance(raw_guards, list):
        raise CartridgeLoadError(f"`guards` on transition to '{target}' in '{state_name}' must be a list.")
    guards = [_parse_guard(g, idx) for idx, g in enumerate(raw_guards)]

    bypass_default = target in (".BACK", ".PREVIOUS")
    bypass = bool(raw.get("bypass_guards", raw.get("bypass_state_guards", bypass_default)))

    failure_policy = _parse_failure_policy(raw) if _has_explicit_failure_policy(raw) else None

    return TransitionConfig(
        target=target,
        id=str(raw["id"]) if raw.get("id") else None,
        when=str(when),
        guards=guards,
        failure_policy=failure_policy,
        bypass_state_guards=bypass,
    )


def _parse_state(
    name: str,
    raw: Any,
    constants: dict[str, Any] | None = None,
    active_provider: str | None = None,
    default_provider: str | None = None,
    provider_models: dict[str, dict[str, str]] | None = None,
) -> StateConfig:
    if not isinstance(raw, dict):
        raise CartridgeLoadError(f"State '{name}' must be a mapping, got {type(raw).__name__}")

    eff_consts = constants or {}
    prompt = raw.get("prompt", "")
    if not isinstance(prompt, str) and not callable(prompt):
        raise CartridgeLoadError(
            f"`prompt` in state '{name}' must be a string or callable, got {type(prompt).__name__}"
        )

    raw_transitions = raw.get("transitions") if "transitions" in raw else raw.get("events", [])
    if raw_transitions is None:
        raw_transitions = []
    if not isinstance(raw_transitions, list):
        raise CartridgeLoadError(f"The transitions/events variable in state '{name}' must be a list.")

    transitions: list[TransitionConfig] = []
    for idx, t in enumerate(raw_transitions):
        if isinstance(t, dict) and not _matches_constant_predicates(
            t, eff_consts, f"state '{name}' transition #{idx}"
        ):
            continue
        transitions.append(_parse_transition(t, name, idx))

    raw_guards = raw.get("guards") or []
    if not isinstance(raw_guards, list):
        raise CartridgeLoadError(f"`guards` in state '{name}' must be a list.")
    guards = [_parse_guard(g, idx) for idx, g in enumerate(raw_guards)]

    before = raw.get("before")
    if before is not None and not callable(before):
        raise CartridgeLoadError(f"`before` hook in state '{name}' must be callable.")

    on_enter = _parse_hook_list(raw.get("on_enter"), "on_enter", name)
    run_hooks = _parse_hook_list(raw.get("run"), "run", name)
    on_exit = _parse_hook_list(raw.get("on_exit"), "on_exit", name)
    on_fail_hooks = _parse_hook_list(
        raw.get("on_fail_hooks") if "on_fail_hooks" in raw else raw.get("on_fail_hook"),
        "on_fail_hook",
        name,
    )
    subcartridge = _parse_subcartridge(raw.get("subcartridge"), name)

    terminal = bool(raw.get("terminal", False))
    auto_advance = bool(raw.get("auto_advance", raw.get("auto", False)))
    fresh_outputs = bool(raw.get("fresh_outputs", False))
    role = str(raw["role"]) if raw.get("role") is not None else None
    persona_raw = raw.get("persona") or raw.get("actor") or raw.get("agent")
    persona = str(persona_raw) if persona_raw is not None else None
    base_model = str(raw["model"]) if raw.get("model") is not None else None
    state_models = _parse_models_map(raw.get("models") or raw.get("model_alternatives"), f"state '{name}'")
    if base_model and provider_models:
        for prov_k, tier_map in provider_models.items():
            if prov_k not in state_models and base_model in tier_map:
                state_models[prov_k] = tier_map[base_model]
    inferred_base_prov = (
        "anthropic"
        if (base_model and base_model.lower() in ("opus", "sonnet", "haiku"))
        else "gemini"
        if (base_model and base_model.lower() in ("argon", "neon", "hydrogen"))
        else default_provider
    )
    if base_model and inferred_base_prov and inferred_base_prov not in state_models:
        state_models[inferred_base_prov] = base_model
    model = state_models[active_provider] if (active_provider and active_provider in state_models) else base_model
    if active_provider and model is None and base_model and provider_models:
        pm_for_active = provider_models.get(active_provider, {})
        if base_model in pm_for_active:
            model = pm_for_active[base_model]
    worker_raw = raw.get("worker") if "worker" in raw else raw.get("dispatch")
    if isinstance(worker_raw, dict) and active_provider:
        worker_raw = {**worker_raw, "provider": active_provider}
        if active_provider in state_models:
            worker_raw["model"] = state_models[active_provider]
    worker = _parse_worker(
        worker_raw,
        fallback_model=model,
        fallback_provider=active_provider,
        fallback_models=state_models,
        state_name=name,
    )
    if model is None and worker is not None and worker.model is not None:
        model = worker.model

    raw_outputs = raw.get("expected_outputs")
    if raw_outputs is None:
        raw_outputs = raw.get("outputs", raw.get("expected_output", []))
    if isinstance(raw_outputs, str):
        expected_outputs = [raw_outputs]
    elif isinstance(raw_outputs, list):
        expected_outputs = [str(item) for item in raw_outputs]
    else:
        raise CartridgeLoadError(
            f"`expected_outputs` in state '{name}' must be a string or list of strings."
        )

    return StateConfig(
        name=name,
        prompt=prompt,
        persona=persona,
        model=model,
        models=state_models,
        role=role,
        expected_outputs=expected_outputs,
        fresh_outputs=fresh_outputs,
        transitions=transitions,
        guards=guards,
        failure_policy=_parse_failure_policy(raw),
        before=before,
        on_enter=on_enter,
        run=run_hooks,
        on_exit=on_exit,
        on_fail_hooks=on_fail_hooks,
        subcartridge=subcartridge,
        worker=worker,
        auto_advance=auto_advance,
        terminal=terminal,
    )


def normalize_cartridge(
    raw: Any,
    source_path: Path | None = None,
    constants: dict[str, Any] | None = None,
    extra_constant_specs: dict[str, ConstantSpec] | None = None,
) -> Cartridge:
    """Normalize a raw dict (v3 `states:` or legacy v2 top-level states) into a Cartridge."""
    if isinstance(raw, Cartridge):
        if source_path and raw.source_path is None:
            raw.source_path = source_path
        return raw

    if not isinstance(raw, dict):
        raise CartridgeLoadError(
            f"Cartridge root must be a mapping (dict), got {type(raw).__name__}."
        )

    is_v3 = (
        "states" in raw
        and isinstance(raw["states"], dict)
        and not ("prompt" in raw["states"] and ("events" in raw["states"] or "transitions" in raw["states"]))
    )

    default_name = source_path.stem if source_path else "flux-workflow"

    if is_v3:
        merged_specs: dict[str, ConstantSpec] = dict(extra_constant_specs or {})
        merged_specs.update(_parse_constant_specs(raw.get("constants")))
        effective_consts = _resolve_constants(
            merged_specs,
            constants,
            strict_declared=bool(merged_specs),
        )
        raw_states = raw["states"]
        default_prov = _normalize_provider_name(raw.get("model_provider"))
        active_prov = _normalize_provider_name(effective_consts.get("model_provider")) or default_prov
        prov_models = _parse_provider_models(raw.get("provider_models") or raw.get("model_tiers"))
        states = {
            str(state_name): _parse_state(
                str(state_name),
                state_def,
                constants=effective_consts,
                active_provider=active_prov,
                default_provider=default_prov,
                provider_models=prov_models,
            )
            for state_name, state_def in raw_states.items()
            if not isinstance(state_def, dict)
            or _matches_constant_predicates(state_def, effective_consts, f"state '{state_name}'")
        }
        initial_state = str(raw.get("initial_state", "START"))
        top_role = str(raw.get("role", ""))
        if not top_role and initial_state in states and states[initial_state].role:
            top_role = states[initial_state].role or ""
        aliases_raw = raw.get("state_aliases") or {}
        if not isinstance(aliases_raw, dict):
            raise CartridgeLoadError("`state_aliases` must be a mapping of old_state -> new_state.")
        aliases = {
            str(k): str(v)
            for k, v in aliases_raw.items()
            if str(v) in states
        }
        # Preserve invalid aliases pointing to non-existent states when no constants pruned them so validator catches typos
        for k, v in aliases_raw.items():
            if str(v) not in raw_states:
                aliases[str(k)] = str(v)
        provider = active_prov or (str(raw["model_provider"]) if raw.get("model_provider") is not None else None)
        init_data = dict(raw.get("initial_data") or {})
        return Cartridge(
            name=str(raw.get("name", default_name)),
            description=str(raw.get("description", "")),
            role=top_role,
            initial_state=initial_state,
            initial_data=init_data,
            constants=effective_consts,
            constant_specs=merged_specs,
            state_aliases=aliases,
            model_provider=provider,
            provider_models=prov_models,
            states=states,
            source_path=source_path,
            schema_version="3.0",
        )

    eff_v2 = dict(constants or {})
    states = {
        str(state_name): _parse_state(str(state_name), state_def, constants=eff_v2)
        for state_name, state_def in raw.items()
    }
    start_state = states.get("START")
    top_role = (start_state.role or "") if start_state else ""
    return Cartridge(
        name=default_name,
        role=top_role,
        initial_state="START",
        constants=eff_v2,
        states=states,
        source_path=source_path,
        schema_version="2.0",
    )


def load_cartridge(
    path: str | Path | None = None,
    base_dir: Path | None = None,
    state_file: Path | None = None,
    constants: dict[str, Any] | None = None,
    ignore_session_constants: bool = False,
) -> Cartridge:
    """Resolve, read, and normalize a YAML or Python cartridge (binding session constants if active)."""
    search_root = (base_dir or Path.cwd()).resolve()
    resolved = resolve_cartridge_path(path, base_dir=search_root, state_file=state_file)
    merged_consts: dict[str, Any] = {}
    if not ignore_session_constants:
        merged_consts.update(bound_constants_from_session(search_root, state_file=state_file))
    if constants:
        merged_consts.update(constants)

    if resolved.suffix == ".py":
        raw, mod_specs = _load_python_module_raw(resolved, constants=merged_consts)
        return normalize_cartridge(
            raw,
            source_path=resolved,
            constants=merged_consts,
            extra_constant_specs=mod_specs,
        )
    raw_yaml = read_raw_yaml(resolved)
    return normalize_cartridge(raw_yaml, source_path=resolved, constants=merged_consts)


def _check_yaml_serializable(obj: Any, location: str = "cartridge") -> None:
    if callable(obj):
        raise CartridgeLoadError(
            f"Cannot export {location} to static YAML because it contains a Python callable ({obj})."
        )
    if isinstance(obj, dict):
        for k, v in obj.items():
            _check_yaml_serializable(v, f"{location}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _check_yaml_serializable(item, f"{location}[{idx}]")


def export_python_to_yaml(
    path: str | Path,
    output_path: str | Path | None = None,
    base_dir: Path | None = None,
    constants: dict[str, Any] | None = None,
) -> Path:
    """Export a static Python cartridge file to YAML."""
    resolved = resolve_cartridge_path(path, base_dir=base_dir)
    if resolved.suffix != ".py":
        raise CartridgeLoadError(f"Expected a .py cartridge to export, got {resolved}")

    raw = read_raw_python(resolved, constants=constants)
    _check_yaml_serializable(raw)

    dest = Path(output_path).expanduser().resolve() if output_path else resolved.with_suffix(".yaml")
    with dest.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(raw, handle, sort_keys=False, allow_unicode=True)
    return dest
