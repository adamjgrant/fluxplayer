"""Deterministic guardrail ("pass muster") evaluators for Flux Player."""

from __future__ import annotations

import glob
import hashlib
import inspect
import json
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

from flux_player.models import GuardContext, GuardResult, GuardSpec
from flux_player.renderer import render_template_value

SKIP_DIRS = frozenset({".git", ".venv", "venv", "myenv", "__pycache__", "node_modules", ".flux", "dist", "build"})
MAX_DETAILS_CHARS = 2000


def _truncate_output(text: str, limit: int = MAX_DETAILS_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    half = limit // 2 - 20
    return f"{cleaned[:half]}\n... [truncated {len(cleaned) - limit} chars] ...\n{cleaned[-half:]}"


def _resolve_path(raw_path: str, working_dir: Path) -> Path:
    candidate = Path(raw_path).expanduser()
    return candidate if candidate.is_absolute() else (working_dir / candidate)


def snapshot_file_metadata(path: Path) -> dict[str, Any] | None:
    """Capture mtime_ns, byte size, and SHA-256 (for <= 10 MB files) for stale-artifact detection."""
    if not path.is_file():
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    digest = ""
    if st.st_size <= 10 * 1024 * 1024:
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            digest = ""
    return {
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "sha256": digest,
    }


def _expand_ref_paths(raw_ref: str, working_dir: Path) -> list[Path]:
    resolved = _resolve_path(raw_ref, working_dir)
    s = str(resolved)
    if any(ch in s for ch in ("*", "?", "[")):
        return [Path(m) for m in sorted(glob.glob(s)) if Path(m).exists()]
    return [resolved] if resolved.exists() else []


def _check_freshness(raw_target: str, target: Path, spec: GuardSpec, ctx: GuardContext) -> list[str]:
    """Verify `modified_since_state_entry` and `newer_than` constraints on an existing path."""
    errors: list[str] = []
    if not target.is_file():
        return errors

    try:
        target_stat = target.stat()
    except OSError:
        return errors

    if spec.modified_since_state_entry:
        rel_key = (
            str(target.relative_to(ctx.working_dir))
            if target.is_relative_to(ctx.working_dir)
            else str(target)
        )
        snap = ctx.entry_snapshots.get(rel_key) or ctx.entry_snapshots.get(raw_target)
        if snap is not None:
            cur = snapshot_file_metadata(target)
            if cur is not None:
                mtime_advanced = cur["mtime_ns"] > int(snap.get("mtime_ns", 0))
                content_changed = bool(cur.get("sha256") and snap.get("sha256") and cur["sha256"] != snap["sha256"])
                size_changed = cur["size"] != int(snap.get("size", -1))
                if not (mtime_advanced or content_changed or size_changed):
                    errors.append(
                        f"{raw_target} is stale (unchanged since entering state `{ctx.state}`; regenerate or update it)"
                    )
        elif ctx.state_entered_at is not None and target_stat.st_mtime < (ctx.state_entered_at - 0.005):
            # Fallback if file wasn't in pre-captured expected_outputs snapshot
            errors.append(
                f"{raw_target} is older than state `{ctx.state}` entry (stale output from an earlier pass)"
            )

    for ref_expr in spec.newer_than:
        ref_matches = _expand_ref_paths(ref_expr, ctx.working_dir)
        for ref_path in ref_matches:
            if not ref_path.is_file():
                continue
            try:
                ref_stat = ref_path.stat()
            except OSError:
                continue
            if target_stat.st_mtime_ns < ref_stat.st_mtime_ns:
                ref_label = (
                    str(ref_path.relative_to(ctx.working_dir))
                    if ref_path.is_relative_to(ctx.working_dir)
                    else str(ref_path)
                )
                errors.append(
                    f"{raw_target} is older than `{ref_label}` (must be rebuilt/re-verified after `{ref_label}` changed)"
                )
                break

    return errors


def _iter_text_files(target: Path) -> Iterator[Path]:
    if target.is_file():
        yield target
        return
    if not target.is_dir():
        return
    for root, dirs, files in os.walk(target):
        dirs[:] = [d for d in sorted(dirs) if d not in SKIP_DIRS]
        for fname in sorted(files):
            fpath = Path(root) / fname
            yield fpath


def _lookup_dotted_key(data: dict[str, Any], dotted_key: str) -> tuple[bool, Any]:
    current: Any = data
    for part in dotted_key.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return False, None
    return True, current


def _eval_command(spec: GuardSpec, ctx: GuardContext) -> GuardResult:
    if not spec.command:
        return GuardResult(spec.name, False, "Command guard has an empty command.")

    cwd = _resolve_path(spec.cwd, ctx.working_dir) if spec.cwd else ctx.working_dir
    if not cwd.exists():
        return GuardResult(spec.name, False, f"Guard working directory does not exist: {cwd}")

    env = os.environ.copy()
    env["FLUX_STATE"] = ctx.state
    env["FLUX_TARGET"] = ctx.target
    env["FLUX_ATTEMPT"] = str(ctx.attempt)
    env["FLUX_WORKING_DIR"] = str(ctx.working_dir)
    if ctx.cartridge_dir is not None:
        env["FLUX_CARTRIDGE_DIR"] = str(ctx.cartridge_dir)
    try:
        env["FLUX_DATA_JSON"] = json.dumps(ctx.data)
    except TypeError:
        env["FLUX_DATA_JSON"] = "{}"
    try:
        env["FLUX_CONSTANTS_JSON"] = json.dumps(ctx.constants)
    except TypeError:
        env["FLUX_CONSTANTS_JSON"] = "{}"

    try:
        proc = subprocess.run(
            spec.command,
            shell=True,
            check=False,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=spec.timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or "") + "\n" + (exc.stderr or "")
        return GuardResult(
            spec.name,
            False,
            spec.fail_message or f"Command `{spec.command}` timed out after {spec.timeout}s.",
            details=_truncate_output(partial),
        )

    combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    if proc.returncode == spec.expect_exit_code:
        return GuardResult(
            spec.name,
            True,
            f"Command `{spec.command}` exited with {proc.returncode}.",
            details=_truncate_output(combined),
        )

    msg = spec.fail_message or (
        f"Command `{spec.command}` failed with exit code {proc.returncode} "
        f"(expected {spec.expect_exit_code})."
    )
    return GuardResult(spec.name, False, msg, details=_truncate_output(combined))


def _eval_file_exists(spec: GuardSpec, ctx: GuardContext) -> GuardResult:
    missing: list[str] = []
    empty: list[str] = []
    stale: list[str] = []

    for raw in spec.paths:
        target = _resolve_path(raw, ctx.working_dir)
        if not target.exists():
            missing.append(raw)
            continue
        if spec.non_empty:
            if target.is_file():
                if target.stat().st_size == 0 or not target.read_text(encoding="utf-8", errors="ignore").strip():
                    empty.append(raw)
                    continue
            elif target.is_dir() and not any(target.iterdir()):
                empty.append(raw)
                continue
        stale.extend(_check_freshness(raw, target, spec, ctx))

    if not missing and not empty and not stale:
        return GuardResult(spec.name, True, f"Verified paths: {', '.join(spec.paths)}")

    problems: list[str] = []
    if missing:
        problems.append(f"missing: {', '.join(missing)}")
    if empty:
        problems.append(f"empty: {', '.join(empty)}")
    if stale:
        problems.extend(stale)
    msg = spec.fail_message or f"File check failed ({'; '.join(problems)})."
    return GuardResult(spec.name, False, msg)


def _matches_pattern(text: str, pattern: str, regex: bool) -> re.Match[str] | bool:
    if regex:
        return re.search(pattern, text, flags=re.MULTILINE) or False
    return pattern in text


def _eval_file_contains(spec: GuardSpec, ctx: GuardContext, negate: bool = False) -> GuardResult:
    assert spec.pattern is not None
    missing_paths: list[str] = []
    violations: list[str] = []

    for raw in spec.paths:
        target = _resolve_path(raw, ctx.working_dir)
        if not target.exists():
            missing_paths.append(raw)
            continue

        violations.extend(_check_freshness(raw, target, spec, ctx))

        if not negate:
            matched_any = False
            for fpath in _iter_text_files(target):
                try:
                    content = fpath.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                if _matches_pattern(content, spec.pattern, spec.regex):
                    matched_any = True
                    break
            if not matched_any:
                violations.append(f"{raw} does not match '{spec.pattern}'")
        else:
            for fpath in _iter_text_files(target):
                try:
                    content = fpath.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                for line_no, line in enumerate(content.splitlines(), start=1):
                    if _matches_pattern(line, spec.pattern, spec.regex):
                        rel = fpath.relative_to(ctx.working_dir) if fpath.is_relative_to(ctx.working_dir) else fpath
                        violations.append(f"{rel}:{line_no}: {line.strip()[:120]}")
                        break
                else:
                    if spec.regex and _matches_pattern(content, spec.pattern, True):
                        rel = fpath.relative_to(ctx.working_dir) if fpath.is_relative_to(ctx.working_dir) else fpath
                        violations.append(f"{rel}: matched forbidden pattern '{spec.pattern}'")

    if missing_paths:
        msg = spec.fail_message or f"Target file(s) not found: {', '.join(missing_paths)}"
        return GuardResult(spec.name, False, msg)

    if violations:
        default_msg = (
            f"Forbidden pattern '{spec.pattern}' found."
            if negate
            else f"Required pattern '{spec.pattern}' missing or stale."
        )
        return GuardResult(
            spec.name,
            False,
            spec.fail_message or default_msg,
            details=_truncate_output("\n".join(violations)),
        )

    return GuardResult(spec.name, True, "Content pattern check passed.")


def _eval_structured_file(spec: GuardSpec, ctx: GuardContext, fmt: str) -> GuardResult:
    errors: list[str] = []

    for raw in spec.paths:
        target = _resolve_path(raw, ctx.working_dir)
        if not target.is_file():
            errors.append(f"{raw}: file does not exist")
            continue
        errors.extend(_check_freshness(raw, target, spec, ctx))
        try:
            text = target.read_text(encoding="utf-8")
            parsed = json.loads(text) if fmt == "json" else yaml.safe_load(text)
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"{raw}: invalid {fmt.upper()} ({exc})")
            continue

        if spec.non_empty and parsed in (None, "", [], {}):
            errors.append(f"{raw}: {fmt.upper()} content must be non-empty")
            continue

        if (spec.required_keys or spec.expected_values) and not isinstance(parsed, dict):
            errors.append(f"{raw}: expected top-level mapping/object, got {type(parsed).__name__}")
            continue

        if isinstance(parsed, dict):
            for key in spec.required_keys:
                found, val = _lookup_dotted_key(parsed, key)
                if not found or val is None or (spec.non_empty and val in ("", [], {})):
                    errors.append(f"{raw}: missing or empty required key '{key}'")
            for key, expected in spec.expected_values.items():
                found, actual = _lookup_dotted_key(parsed, key)
                if not found or actual != expected:
                    errors.append(f"{raw}: key '{key}' expected {expected!r}, got {actual!r}")

    if errors:
        return GuardResult(
            spec.name,
            False,
            spec.fail_message or f"{fmt.upper()} validation failed.",
            details="\n".join(errors),
        )
    return GuardResult(spec.name, True, f"Valid {fmt.upper()}: {', '.join(spec.paths)}")


def _eval_data_has(spec: GuardSpec, ctx: GuardContext) -> GuardResult:
    errors: list[str] = []

    for key in spec.required_keys:
        found, val = _lookup_dotted_key(ctx.data, key)
        if not found or val is None:
            errors.append(f"missing session data key '{key}' (pass via `--set {key}=...` or `--data`)")
        elif spec.non_empty and val in ("", [], {}):
            errors.append(f"session data key '{key}' must be non-empty")

    for key, expected in spec.expected_values.items():
        found, actual = _lookup_dotted_key(ctx.data, key)
        if not found or actual != expected:
            errors.append(f"session data '{key}' expected {expected!r}, got {actual!r}")

    if errors:
        return GuardResult(
            spec.name,
            False,
            spec.fail_message or "Session data validation failed.",
            details="\n".join(errors),
        )
    return GuardResult(spec.name, True, "Session data requirements satisfied.")


def _eval_callable(spec: GuardSpec, ctx: GuardContext) -> GuardResult:
    if not callable(spec.func):
        return GuardResult(spec.name, False, f"Guard '{spec.name}' has no callable function.")

    sig = inspect.signature(spec.func)
    params = list(sig.parameters.values())
    try:
        if not params:
            raw_result = spec.func()
        elif len(params) == 1 and params[0].name == "data":
            raw_result = spec.func(ctx.data)
        elif len(params) == 1:
            raw_result = spec.func(ctx)
        else:
            raw_result = spec.func(ctx.data, ctx)
    except Exception as exc:  # noqa: BLE001 — user-supplied guard boundary
        return GuardResult(
            spec.name,
            False,
            spec.fail_message or f"Callable guard '{spec.name}' raised {type(exc).__name__}: {exc}",
        )

    if isinstance(raw_result, GuardResult):
        return raw_result
    if isinstance(raw_result, bool):
        if raw_result:
            return GuardResult(spec.name, True, "Callable guard passed.")
        return GuardResult(
            spec.name,
            False,
            spec.fail_message or f"Callable guard '{spec.name}' returned False.",
        )
    if isinstance(raw_result, tuple) and len(raw_result) == 2:
        passed, message = raw_result
        return GuardResult(spec.name, bool(passed), str(message))
    if isinstance(raw_result, str):
        return GuardResult(spec.name, False, raw_result)

    return GuardResult(
        spec.name,
        False,
        f"Callable guard '{spec.name}' returned unsupported value {raw_result!r} (return bool, GuardResult, or (bool, msg)).",
    )


def _extra_vars_from_ctx(ctx: GuardContext) -> dict[str, Any]:
    extra: dict[str, Any] = {
        **ctx.constants,
        "constants": dict(ctx.constants),
        "state": ctx.state,
        "target": ctx.target,
        "attempt": ctx.attempt,
        "working_dir": str(ctx.working_dir),
    }
    if ctx.cartridge_dir is not None:
        extra["cartridge_dir"] = str(ctx.cartridge_dir)
    return extra


def _interp(text: str, ctx: GuardContext) -> str:
    return render_template_value(
        text,
        data=ctx.data,
        extra_vars=_extra_vars_from_ctx(ctx),
    )


def _materialize_spec(spec: GuardSpec, ctx: GuardContext) -> GuardSpec:
    """Interpolate `{data.*}`, `{vol}`, `{cartridge_dir}`, `{working_dir}` in guard specs."""
    return GuardSpec(
        kind=spec.kind,
        name=_interp(spec.name, ctx),
        command=_interp(spec.command, ctx) if spec.command is not None else None,
        cwd=_interp(spec.cwd, ctx) if spec.cwd is not None else None,
        timeout=spec.timeout,
        expect_exit_code=spec.expect_exit_code,
        paths=[_interp(p, ctx) for p in spec.paths],
        non_empty=spec.non_empty,
        pattern=_interp(spec.pattern, ctx) if spec.pattern is not None else None,
        regex=spec.regex,
        required_keys=[_interp(k, ctx) for k in spec.required_keys],
        expected_values=dict(spec.expected_values),
        func=spec.func,
        fail_message=_interp(spec.fail_message, ctx) if spec.fail_message is not None else None,
        newer_than=[_interp(p, ctx) for p in spec.newer_than],
        modified_since_state_entry=spec.modified_since_state_entry,
    )


def evaluate_guard(spec: GuardSpec, ctx: GuardContext) -> GuardResult:
    """Evaluate a single GuardSpec against the current GuardContext."""
    spec = _materialize_spec(spec, ctx)
    if spec.kind == "command":
        return _eval_command(spec, ctx)
    if spec.kind == "file_exists":
        return _eval_file_exists(spec, ctx)
    if spec.kind == "file_contains":
        return _eval_file_contains(spec, ctx, negate=False)
    if spec.kind == "file_not_contains":
        return _eval_file_contains(spec, ctx, negate=True)
    if spec.kind == "json_valid":
        return _eval_structured_file(spec, ctx, fmt="json")
    if spec.kind == "yaml_valid":
        return _eval_structured_file(spec, ctx, fmt="yaml")
    if spec.kind == "data_has":
        return _eval_data_has(spec, ctx)
    if spec.kind == "callable":
        return _eval_callable(spec, ctx)
    return GuardResult(spec.name, False, f"Unsupported guard kind: {spec.kind}")
