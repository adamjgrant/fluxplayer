"""Persisted state machine engine, sub-cartridge delegation, hooks, locking, and session management."""

from __future__ import annotations

import contextlib
import copy
import fcntl
import inspect
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flux_player.guards import evaluate_guard, snapshot_file_metadata
from flux_player.loader import load_cartridge
from flux_player.models import (
    AuditEntry,
    Cartridge,
    FailurePolicy,
    GuardContext,
    GuardResult,
    GuardSpec,
    HookSpec,
    PromptValue,
    SessionState,
    StateConfig,
    StepOutcome,
    SubcartridgeSpec,
    TransitionConfig,
)
from flux_player.renderer import (
    RenderStyle,
    render_raw_prompt,
    render_step_output,
    render_template_value,
)

MAX_AUTO_ADVANCE_STEPS = 10


class FluxError(Exception):
    """Base exception for runtime Flux engine errors."""


class StateNotFoundError(FluxError, ValueError):
    """Requested or current state does not exist in the cartridge."""


class InvalidTransitionError(FluxError, ValueError):
    """Requested transition is not allowed from the current state."""


class StateMismatchError(FluxError, ValueError):
    """Caller passed `-s` that conflicts with persisted session state."""


class ConstantMutationError(FluxError, ValueError):
    """Caller attempted to mutate or override an immutable session constant."""


class HookExecutionError(FluxError):
    """Lifecycle or deterministic state `run` hook failed."""


def default_state_file(working_dir: Path | None = None) -> Path:
    env_override = os.environ.get("FLUX_STATE_FILE")
    if env_override:
        return Path(env_override).expanduser().resolve()
    base = (working_dir or Path.cwd()).resolve()
    return base / ".flux" / "state.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _coerce_interpolated_value(raw: str) -> Any:
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def _format_guard_errors(failed_guards: list[GuardResult]) -> str:
    lines: list[str] = []
    for g in failed_guards:
        lines.append(f"- [{g.guard_name}] {g.message}")
        if g.details:
            indented = "\n".join(f"    {line}" for line in g.details.splitlines())
            lines.append(indented)
    return "\n".join(lines)


class FluxEngine:
    """Deterministic state machine execution engine with persisted sessions, hooks, and sub-cartridges."""

    def __init__(
        self,
        cartridge: Cartridge,
        working_dir: Path | None = None,
        state_file: Path | None = None,
        style: RenderStyle = "agent",
    ) -> None:
        self.cartridge = cartridge
        self.working_dir = (working_dir or Path.cwd()).resolve()
        self.cartridge_dir = (
            cartridge.source_path.parent.resolve()
            if cartridge.source_path is not None
            else self.working_dir
        )
        self.state_file = (state_file or default_state_file(self.working_dir)).resolve()
        self.audit_file = self.state_file.parent / "audit.jsonl"
        self.lock_file = self.state_file.parent / f".{self.state_file.name}.lock"
        self.style: RenderStyle = style
        self._lock_depth = 0

    @contextlib.contextmanager
    def _session_lock(self, enabled: bool = True) -> Iterator[None]:
        """Acquire a re-entrant advisory file lock around session mutations."""
        if not enabled or self._lock_depth > 0:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return

        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o644)
        self._lock_depth += 1
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
                self._lock_depth -= 1

    def _extra_vars(self, state_name: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        base: dict[str, Any] = {
            **self.cartridge.constants,
            "constants": dict(self.cartridge.constants),
            "state": state_name,
            "working_dir": str(self.working_dir),
            "cartridge_dir": str(self.cartridge_dir),
        }
        if extra:
            base.update(extra)
        return base

    def _guard_constant_writes(self, updates: dict[str, Any] | None) -> None:
        if not updates or not self.cartridge.constants:
            return
        for key, val in updates.items():
            if key in self.cartridge.constants and val != self.cartridge.constants[key]:
                raise ConstantMutationError(
                    f"Cannot overwrite immutable cartridge constant '{key}' "
                    f"(locked to {self.cartridge.constants[key]!r}) via session data."
                )

    def _verify_session_constants(self, session: SessionState) -> None:
        if not session.constants:
            if self.cartridge.constants:
                session.constants = copy.deepcopy(self.cartridge.constants)
            return
        for key, bound_val in session.constants.items():
            cur_val = self.cartridge.constants.get(key)
            if key not in self.cartridge.constants or cur_val != bound_val:
                raise ConstantMutationError(
                    f"Active session has locked constant '{key}={bound_val!r}', "
                    f"which conflicts with '{key}={cur_val!r}'. "
                    "Pass `flux start --reset -D ...` to start a new session with different constants."
                )

    def _make_ctx(
        self,
        state: str,
        target: str,
        session: SessionState,
        attempt: int = 0,
    ) -> GuardContext:
        return GuardContext(
            state=state,
            target=target,
            data=session.data,
            history=list(session.history),
            attempt=attempt,
            working_dir=self.working_dir,
            cartridge_dir=self.cartridge_dir,
            state_entered_at=session.state_entered_at,
            entry_snapshots=dict(session.entry_snapshots),
            constants=copy.deepcopy(self.cartridge.constants),
        )

    def has_session(self) -> bool:
        return self.state_file.is_file()

    def _resolve_alias(self, state_name: str) -> str:
        cur = state_name
        seen: set[str] = set()
        while (
            cur not in self.cartridge.states
            and cur in self.cartridge.state_aliases
            and cur not in seen
        ):
            seen.add(cur)
            cur = self.cartridge.state_aliases[cur]
        return cur

    def _apply_aliases(self, session: SessionState) -> bool:
        changed = False
        mapped_cur = self._resolve_alias(session.current_state)
        if mapped_cur != session.current_state:
            session.current_state = mapped_cur
            changed = True
        mapped_hist = [self._resolve_alias(h) for h in session.history]
        if mapped_hist != session.history:
            session.history = mapped_hist
            changed = True
        return changed

    def load_session(self) -> SessionState | None:
        if not self.state_file.is_file():
            return None
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        session = SessionState.from_dict(raw)
        self._apply_aliases(session)
        return session

    def save_session(self, session: SessionState) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if not session.cartridge_path and self.cartridge.source_path is not None:
            session.cartridge_path = str(self.cartridge.source_path)
        payload = json.dumps(session.to_dict(), indent=2, sort_keys=False)
        fd, tmp_path = tempfile.mkstemp(dir=str(self.state_file.parent), prefix=".state_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
            os.replace(tmp_path, self.state_file)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    def _append_audit_entry(
        self,
        session: SessionState,
        entry: AuditEntry,
        persist: bool = True,
    ) -> None:
        if not entry.cartridge:
            entry.cartridge = self.cartridge.name
        session.audit_log.append(entry)
        if persist:
            self.audit_file.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry.to_dict()) + "\n")

    def read_audit_log(self, limit: int | None = None) -> list[AuditEntry]:
        """Read full append-only `.flux/audit.jsonl` (falling back to session `audit_log`)."""
        entries: list[AuditEntry] = []
        if self.audit_file.is_file():
            for line in self.audit_file.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    entries.append(AuditEntry.from_dict(json.loads(stripped)))
                except ValueError:
                    continue
        else:
            session = self.load_session()
            if session is not None:
                entries = list(session.audit_log)
        if limit is not None and limit > 0:
            return entries[-limit:]
        return entries

    def reset_session(self) -> bool:
        removed = False
        if self.state_file.is_file():
            self.state_file.unlink()
            removed = True
        sub_dir = self.state_file.parent / "sub"
        if sub_dir.is_dir():
            for child in sub_dir.glob("*.json"):
                child.unlink(missing_ok=True)
        return removed

    def get_worker_status(self, session: SessionState | None = None) -> dict[str, Any] | None:
        sess = session if session is not None else self.load_session()
        if sess is None or sess.active_worker is None:
            return None
        info = dict(sess.active_worker)
        pid = int(info.get("pid", 0) or 0)
        info["alive"] = _pid_is_alive(pid) if pid else True
        return info

    def claim_worker(
        self,
        worker_id: str | None = None,
        pid: int | None = None,
    ) -> dict[str, Any]:
        """Record an active worker lease in `.flux/state.json`."""
        with self._session_lock(enabled=True):
            session = self.load_session()
            if session is None:
                session = self._init_session(persist_subcartridges=True)
            actual_pid = int(pid if pid is not None else os.getpid())
            now = _utc_now()
            lease = {
                "worker_id": worker_id or f"pid-{actual_pid}",
                "pid": actual_pid,
                "state": session.current_state,
                "claimed_at": now,
                "heartbeat_at": now,
            }
            session.active_worker = lease
            self.save_session(session)
            result = dict(lease)
            result["alive"] = _pid_is_alive(actual_pid)
            return result

    def release_worker(self, worker_id: str | None = None) -> bool:
        """Release an active worker lease in `.flux/state.json`."""
        with self._session_lock(enabled=True):
            session = self.load_session()
            if session is None or session.active_worker is None:
                return False
            if worker_id and session.active_worker.get("worker_id") != worker_id:
                return False
            session.active_worker = None
            self.save_session(session)
            return True

    def _invoke_callable_hook(
        self,
        fn: Any,
        data: dict[str, Any],
        ctx: GuardContext,
    ) -> dict[str, Any]:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        if not params:
            updated = fn()
        elif len(params) == 1 and params[0].name == "ctx":
            updated = fn(ctx)
        elif len(params) == 1:
            updated = fn(data)
        else:
            updated = fn(data, ctx)
        if isinstance(updated, dict):
            return updated
        return data

    def _run_hook_spec(
        self,
        spec: HookSpec,
        data: dict[str, Any],
        ctx: GuardContext,
    ) -> dict[str, Any]:
        if spec.func is not None:
            return self._invoke_callable_hook(spec.func, data, ctx)
        if not spec.command:
            return data

        extra = self._extra_vars(ctx.state, {"target": ctx.target, "attempt": ctx.attempt})
        cmd = render_template_value(spec.command, data=data, extra_vars=extra, ctx=ctx)
        cwd_path = self.working_dir
        if spec.cwd:
            raw_cwd = Path(render_template_value(spec.cwd, data=data, extra_vars=extra, ctx=ctx)).expanduser()
            cwd_path = raw_cwd if raw_cwd.is_absolute() else (self.working_dir / raw_cwd)

        env = os.environ.copy()
        env["FLUX_STATE"] = ctx.state
        env["FLUX_TARGET"] = ctx.target
        env["FLUX_ATTEMPT"] = str(ctx.attempt)
        env["FLUX_WORKING_DIR"] = str(self.working_dir)
        env["FLUX_CARTRIDGE_DIR"] = str(self.cartridge_dir)
        try:
            env["FLUX_DATA_JSON"] = json.dumps(data)
        except TypeError:
            env["FLUX_DATA_JSON"] = "{}"
        try:
            env["FLUX_CONSTANTS_JSON"] = json.dumps(self.cartridge.constants)
        except TypeError:
            env["FLUX_CONSTANTS_JSON"] = "{}"

        proc = subprocess.run(
            cmd,
            shell=True,
            check=False,
            cwd=str(cwd_path),
            capture_output=True,
            text=True,
            timeout=spec.timeout,
            env=env,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip() or (proc.stdout or "").strip()
            raise HookExecutionError(
                f"Hook `{spec.name}` exited with code {proc.returncode}"
                + (f": {detail}" if detail else "")
            )

        if spec.parse_json_data and proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout.strip())
                if isinstance(parsed, dict):
                    data = dict(data)
                    data.update(parsed)
            except ValueError as exc:
                raise HookExecutionError(
                    f"Hook `{spec.name}` set `parse_json_data=True` but stdout was not valid JSON: {exc}"
                ) from exc
        return data

    def _resolved_outputs(self, state_cfg: StateConfig, data: dict[str, Any]) -> list[str]:
        extra = self._extra_vars(state_cfg.name)
        return [
            render_template_value(out, data=data, extra_vars=extra)
            for out in state_cfg.expected_outputs
        ]

    def _resolved_worker(self, state_cfg: StateConfig, data: dict[str, Any]) -> dict[str, Any] | None:
        if state_cfg.worker is None:
            return None
        raw = state_cfg.worker.to_dict()
        if "context_files" in raw:
            extra = self._extra_vars(state_cfg.name)
            raw["context_files"] = [
                render_template_value(f, data=data, extra_vars=extra)
                for f in raw["context_files"]
            ]
        return raw

    def _capture_entry_snapshots(
        self,
        state_cfg: StateConfig,
        data: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        snaps: dict[str, dict[str, Any]] = {}
        for rel in self._resolved_outputs(state_cfg, data):
            candidate = Path(rel).expanduser()
            resolved = candidate if candidate.is_absolute() else (self.working_dir / candidate)
            meta = snapshot_file_metadata(resolved)
            if meta is not None:
                key = (
                    str(resolved.relative_to(self.working_dir))
                    if resolved.is_relative_to(self.working_dir)
                    else str(resolved)
                )
                snaps[key] = meta
                snaps[rel] = meta
        return snaps

    def _subcartridge_state_path(self, state_cfg: StateConfig) -> Path:
        assert state_cfg.subcartridge is not None
        if state_cfg.subcartridge.state_file:
            raw = Path(state_cfg.subcartridge.state_file).expanduser()
            return (raw if raw.is_absolute() else (self.working_dir / raw)).resolve()
        return (self.state_file.parent / "sub" / f"{state_cfg.name.lower()}.json").resolve()

    def _subcartridge_engine(self, state_cfg: StateConfig) -> FluxEngine:
        assert state_cfg.subcartridge is not None
        sub_spec = state_cfg.subcartridge
        sub_sf = self._subcartridge_state_path(state_cfg)
        try:
            probe_base = self.cartridge_dir
            probe = load_cartridge(
                sub_spec.path,
                base_dir=probe_base,
                state_file=sub_sf,
                ignore_session_constants=True,
            )
        except FileNotFoundError:
            probe_base = self.working_dir
            probe = load_cartridge(
                sub_spec.path,
                base_dir=probe_base,
                state_file=sub_sf,
                ignore_session_constants=True,
            )
        sub_consts: dict[str, Any] = {}
        if sub_spec.inherit_constants and self.cartridge.constants and probe.constant_specs:
            for ck, cv in self.cartridge.constants.items():
                if ck in probe.constant_specs:
                    sub_consts[ck] = copy.deepcopy(cv)
        for k, v in sub_spec.constants.items():
            sub_consts[k] = v
        sub_cart = load_cartridge(
            sub_spec.path,
            base_dir=probe_base,
            state_file=sub_sf,
            constants=sub_consts or None,
        )
        return FluxEngine(
            cartridge=sub_cart,
            working_dir=self.working_dir,
            state_file=sub_sf,
            style=self.style,
        )

    def _subcartridge_inputs(
        self,
        sub_spec: SubcartridgeSpec,
        parent_data: dict[str, Any],
        parent_state: str,
    ) -> dict[str, Any]:
        merged = copy.deepcopy(parent_data) if sub_spec.inherit_data else {}
        extra = self._extra_vars(parent_state)
        for k, v in sub_spec.data_in.items():
            if isinstance(v, str):
                rendered = render_template_value(v, data=parent_data, extra_vars=extra)
                merged[k] = _coerce_interpolated_value(rendered)
            else:
                merged[k] = copy.deepcopy(v)
        return merged

    def _sync_subcartridge_outputs(
        self,
        sub_spec: SubcartridgeSpec,
        sub_data: dict[str, Any],
        parent_session: SessionState,
    ) -> None:
        if "*" in sub_spec.data_out:
            parent_session.data.update(copy.deepcopy(sub_data))
            return
        for key in sub_spec.data_out:
            if key in sub_data:
                parent_session.data[key] = copy.deepcopy(sub_data[key])

    def _subcartridge_summary(
        self,
        state_cfg: StateConfig,
        parent_session: SessionState,
        persist_if_missing: bool = False,
    ) -> dict[str, Any] | None:
        if state_cfg.subcartridge is None:
            return None
        sub_spec = state_cfg.subcartridge
        sub_engine = self._subcartridge_engine(state_cfg)
        sub_session = sub_engine.load_session()
        if sub_session is None:
            inputs = self._subcartridge_inputs(sub_spec, parent_session.data, state_cfg.name)
            sub_out = sub_engine.start(reset=True, data_updates=inputs, persist=persist_if_missing)
            sub_state_name = sub_out.current_state
            sub_data = sub_out.data
            sub_raw = sub_out.raw_prompt
        else:
            sub_state_name = sub_session.current_state
            sub_data = sub_session.data
            sub_cfg = sub_engine.cartridge.states[sub_state_name]
            dummy_out = StepOutcome(
                passed=True,
                from_state=sub_state_name,
                requested_target=sub_state_name,
                current_state=sub_state_name,
                terminal=sub_cfg.terminal,
                data=copy.deepcopy(sub_data),
            )
            sub_ctx = sub_engine._make_ctx(sub_state_name, sub_state_name, sub_session)
            sub_raw = render_raw_prompt(
                sub_engine.cartridge,
                sub_session,
                dummy_out,
                extra_vars=sub_engine._extra_vars(sub_state_name),
                ctx=sub_ctx,
            )

        sub_state_cfg = sub_engine.cartridge.states[sub_state_name]
        return {
            "cartridge_name": sub_engine.cartridge.name,
            "cartridge_path": str(sub_engine.cartridge.source_path or sub_spec.path),
            "state_file": str(sub_engine.state_file),
            "current_state": sub_state_name,
            "terminal": sub_state_cfg.terminal,
            "persona": sub_state_cfg.persona,
            "model": sub_state_cfg.model,
            "expected_outputs": sub_engine._resolved_outputs(sub_state_cfg, sub_data),
            "allowed_transitions": [t.action_id for t in sub_state_cfg.transitions],
            "data": copy.deepcopy(sub_data),
            "raw_prompt": sub_raw,
        }

    def _enter_state(
        self,
        session: SessionState,
        state_name: str,
        persist_subcartridges: bool = True,
    ) -> None:
        """Run `before`, snapshot pre-existing expected outputs, run `on_enter` + `run`, and init subcartridge."""
        state_cfg = self.cartridge.states[state_name]
        ctx = self._make_ctx(state_name, state_name, session)
        if state_cfg.before is not None:
            session.data = self._invoke_callable_hook(state_cfg.before, session.data, ctx)

        session.state_entered_at = time.time()
        session.entry_snapshots = self._capture_entry_snapshots(state_cfg, session.data)

        ctx = self._make_ctx(state_name, state_name, session)
        for hook in state_cfg.on_enter:
            session.data = self._run_hook_spec(hook, session.data, ctx)
            ctx.data = session.data
        for hook in state_cfg.run:
            session.data = self._run_hook_spec(hook, session.data, ctx)
            ctx.data = session.data

        if state_cfg.subcartridge is not None:
            sub_spec = state_cfg.subcartridge
            sub_engine = self._subcartridge_engine(state_cfg)
            inputs = self._subcartridge_inputs(sub_spec, session.data, state_name)
            if sub_spec.reset_on_enter or not sub_engine.has_session():
                sub_engine.start(reset=True, data_updates=inputs, persist=persist_subcartridges)
            elif persist_subcartridges:
                sub_engine.start(reset=False, data_updates=inputs, persist=True)

    def _init_session(
        self,
        data_updates: dict[str, Any] | None = None,
        persist_subcartridges: bool = True,
    ) -> SessionState:
        init_state = self.cartridge.initial_state
        if init_state not in self.cartridge.states:
            raise StateNotFoundError(
                f"Initial state '{init_state}' does not exist in cartridge '{self.cartridge.name}'."
            )
        data = copy.deepcopy(self.cartridge.initial_data)
        for k, v in self.cartridge.constants.items():
            data.setdefault(k, copy.deepcopy(v))
        if data_updates:
            self._guard_constant_writes(data_updates)
            data.update(data_updates)

        session = SessionState(
            cartridge_path=str(self.cartridge.source_path or ""),
            current_state=init_state,
            history=[],
            data=data,
            constants=copy.deepcopy(self.cartridge.constants),
            attempts={},
            step_count=0,
            last_errors=[],
            audit_log=[],
        )
        self._enter_state(session, init_state, persist_subcartridges=persist_subcartridges)
        return session

    def _finalize_outcome(
        self,
        session: SessionState,
        outcome: StepOutcome,
        first_run: bool = False,
        persist_subcartridges: bool = False,
    ) -> StepOutcome:
        state_cfg = self.cartridge.states[outcome.current_state]
        outcome.constants = copy.deepcopy(self.cartridge.constants)
        outcome.models = dict(state_cfg.models)
        outcome.worker = self._resolved_worker(state_cfg, session.data)
        if outcome.subcartridge_status is None and state_cfg.subcartridge is not None:
            outcome.subcartridge_status = self._subcartridge_summary(
                state_cfg,
                session,
                persist_if_missing=persist_subcartridges,
            )
        ctx = self._make_ctx(outcome.current_state, outcome.requested_target, session, outcome.attempt)
        extra = self._extra_vars(outcome.current_state)
        outcome.raw_prompt = render_raw_prompt(
            cartridge=self.cartridge,
            session=session,
            outcome=outcome,
            extra_vars=extra,
            ctx=ctx,
        )
        outcome.rendered_output = render_step_output(
            cartridge=self.cartridge,
            session=session,
            outcome=outcome,
            first_run=first_run,
            style=self.style,
            extra_vars=extra,
            ctx=ctx,
        )
        return outcome

    def start(
        self,
        reset: bool = False,
        data_updates: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> StepOutcome:
        """Start a new session (or resume existing session unless reset=True)."""
        with self._session_lock(enabled=persist):
            existing = None if reset else self.load_session()
            first_run = existing is None

            if existing is None:
                session = self._init_session(
                    data_updates=data_updates,
                    persist_subcartridges=persist,
                )
            else:
                session = existing
                self._verify_session_constants(session)
                self._guard_constant_writes(data_updates)
                if session.current_state not in self.cartridge.states:
                    session = self._init_session(
                        data_updates=data_updates,
                        persist_subcartridges=persist,
                    )
                    first_run = True
                elif data_updates:
                    session.data.update(data_updates)

            if persist:
                self.save_session(session)

            state_cfg = self.cartridge.states[session.current_state]
            outcome = StepOutcome(
                passed=True,
                from_state=session.current_state,
                requested_target=session.current_state,
                current_state=session.current_state,
                persona=state_cfg.persona,
                model=state_cfg.model,
                expected_outputs=self._resolved_outputs(state_cfg, session.data),
                terminal=state_cfg.terminal,
                data=copy.deepcopy(session.data),
            )
            return self._finalize_outcome(
                session,
                outcome,
                first_run=first_run,
                persist_subcartridges=persist,
            )

    def prompt(
        self,
        raw: bool = False,
        state_override: str | None = None,
    ) -> str:
        """Render instructions for the active (or specified) state without mutating `.flux/state.json`."""
        session = self.load_session()
        if session is None:
            session = self._init_session(persist_subcartridges=False)
        if state_override is not None:
            resolved = self._resolve_alias(state_override)
            if resolved not in self.cartridge.states:
                raise StateNotFoundError(f"State '{state_override}' does not exist in cartridge.")
            session = copy.deepcopy(session)
            session.current_state = resolved

        state_cfg = self.cartridge.states[session.current_state]
        outcome = StepOutcome(
            passed=not bool(session.last_errors),
            from_state=session.current_state,
            requested_target=session.current_state,
            current_state=session.current_state,
            persona=state_cfg.persona,
            model=state_cfg.model,
            expected_outputs=self._resolved_outputs(state_cfg, session.data),
            remediation_message="\n".join(session.last_errors) if session.last_errors else "",
            terminal=state_cfg.terminal,
            data=copy.deepcopy(session.data),
        )
        self._finalize_outcome(session, outcome, first_run=False, persist_subcartridges=False)
        return outcome.raw_prompt if raw else outcome.rendered_output

    def check(
        self,
        target: str | None = None,
        data_updates: dict[str, Any] | None = None,
    ) -> StepOutcome:
        """Dry-run guardrails for `target` (or `.AUTO` when omitted) without mutating state or retry counters."""
        chosen = target or ".AUTO"
        return self.step(target=chosen, data_updates=data_updates, dry_run=True)

    def goto(
        self,
        target_state: str,
        reason: str,
        data_updates: dict[str, Any] | None = None,
    ) -> StepOutcome:
        """Explicitly jump to `target_state` as an audited operator override."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise ValueError("`flux goto` requires a non-empty `--reason` for the audit log.")
        resolved = self._resolve_alias(target_state)
        if resolved not in self.cartridge.states:
            raise StateNotFoundError(f"The target state '{target_state}' does not exist in the cartridge.")

        with self._session_lock(enabled=True):
            session = self.load_session()
            if session is None:
                session = self._init_session(persist_subcartridges=True)
            else:
                self._verify_session_constants(session)
            from_state = session.current_state
            if data_updates:
                self._guard_constant_writes(data_updates)
                session.data.update(data_updates)
            if from_state != resolved:
                session.history.append(from_state)
            session.current_state = resolved
            session.last_errors = []
            self._enter_state(session, resolved, persist_subcartridges=True)
            session.step_count += 1
            self._append_audit_entry(
                session,
                AuditEntry(
                    timestamp=_utc_now(),
                    from_state=from_state,
                    requested_target=resolved,
                    resolved_state=resolved,
                    passed=True,
                    event="goto",
                    note=clean_reason,
                ),
                persist=True,
            )
            self.save_session(session)

            dest_cfg = self.cartridge.states[resolved]
            outcome = StepOutcome(
                passed=True,
                from_state=from_state,
                requested_target=resolved,
                current_state=resolved,
                persona=dest_cfg.persona,
                model=dest_cfg.model,
                expected_outputs=self._resolved_outputs(dest_cfg, session.data),
                terminal=dest_cfg.terminal,
                data=copy.deepcopy(session.data),
            )
            return self._finalize_outcome(session, outcome, persist_subcartridges=True)

    def _find_transition(self, state_name: str, target: str) -> TransitionConfig | None:
        state_cfg = self.cartridge.states[state_name]
        for t in state_cfg.transitions:
            if t.action_id == target or t.target == target:
                return t
        return None

    def _resolve_target_name(
        self,
        raw_target: str,
        from_state: str,
        history: list[str],
        fallback_if_empty_history: str | None = None,
    ) -> tuple[str, list[str]]:
        """Resolve .SELF / .BACK / named state and compute resulting history stack."""
        new_history = list(history)
        if raw_target == ".SELF":
            return from_state, new_history

        if raw_target in (".BACK", ".PREVIOUS"):
            if new_history:
                prev = new_history.pop()
                return prev, new_history
            if fallback_if_empty_history is not None:
                return fallback_if_empty_history, new_history
            raise InvalidTransitionError(
                f"Cannot go {raw_target} from state '{from_state}': state history is empty."
            )

        mapped = self._resolve_alias(raw_target)
        if mapped not in self.cartridge.states:
            raise StateNotFoundError(f"The target state '{raw_target}' does not exist in the cartridge.")

        if mapped != from_state:
            if new_history and new_history[-1] == mapped:
                new_history.pop()
            else:
                new_history.append(from_state)
        return mapped, new_history

    def _build_remediation_message(
        self,
        policy: FailurePolicy,
        escalated: bool,
        failed_guards: list[GuardResult],
        from_state: str,
        requested_target: str,
        resolved_state: str,
        attempt: int,
        previous_state: str,
        data: dict[str, Any],
    ) -> str:
        errors_str = _format_guard_errors(failed_guards)
        template_choice: PromptValue | None = (
            (policy.max_retries_prompt or policy.fail_prompt) if escalated else policy.fail_prompt
        )

        context_vars = self._extra_vars(
            resolved_state,
            {
                "errors": errors_str,
                "attempt": attempt,
                "max_retries": policy.max_retries if policy.max_retries is not None else "∞",
                "from_state": from_state,
                "target": requested_target,
                "previous_state": previous_state,
                "data": data,
            },
        )

        if template_choice is not None:
            rendered = render_template_value(template_choice, data=data, extra_vars=context_vars)
            if isinstance(template_choice, str) and "{errors}" not in template_choice:
                return f"{rendered.strip()}\n\nFailed checks:\n{errors_str}"
            return rendered.strip()

        retry_clause = (
            f" (attempt {attempt}/{policy.max_retries})"
            if policy.max_retries is not None
            else f" (attempt {attempt})"
        )
        routing_clause = (
            f"Staying in `{resolved_state}` to fix and retry."
            if resolved_state == from_state
            else f"Routing from `{from_state}` to `{resolved_state}`."
        )
        return (
            f"Transition `{from_state}` -> `{requested_target}` blocked by guardrails{retry_clause}. "
            f"{routing_clause}\n\nFailed checks:\n{errors_str}"
        )

    def _build_state_guards(
        self,
        state_cfg: StateConfig,
        session: SessionState,
        bypass: bool,
    ) -> list[GuardSpec]:
        if bypass:
            return []
        guards: list[GuardSpec] = []
        if state_cfg.subcartridge is not None:
            sub_spec = state_cfg.subcartridge

            def _check_subcartridge_complete(_ctx: GuardContext) -> GuardResult:
                sub_engine = self._subcartridge_engine(state_cfg)
                sub_sess = sub_engine.load_session()
                if sub_sess is None:
                    return GuardResult(
                        "subcartridge_complete",
                        False,
                        f"Sub-cartridge `{sub_engine.cartridge.name}` has not been started yet.",
                    )
                sub_cur = sub_sess.current_state
                sub_st = sub_engine.cartridge.states.get(sub_cur)
                if sub_st is None or not sub_st.terminal:
                    return GuardResult(
                        "subcartridge_complete",
                        False,
                        f"Sub-cartridge `{sub_engine.cartridge.name}` is at `{sub_cur}` (must reach a terminal state before exiting `{state_cfg.name}`).",
                    )
                expected_in = self._subcartridge_inputs(sub_spec, session.data, state_cfg.name)
                for k in sub_spec.data_in:
                    if sub_sess.data.get(k) != expected_in.get(k):
                        return GuardResult(
                            "subcartridge_complete",
                            False,
                            f"Sub-cartridge `{sub_engine.cartridge.name}` state is for `{k}={sub_sess.data.get(k)!r}`, expected `{expected_in.get(k)!r}`.",
                        )
                return GuardResult(
                    "subcartridge_complete",
                    True,
                    f"Sub-cartridge `{sub_engine.cartridge.name}` reached terminal state `{sub_cur}`.",
                )

            guards.append(
                GuardSpec(
                    kind="callable",
                    name=f"subcartridge({sub_spec.path})",
                    func=_check_subcartridge_complete,
                )
            )

        if state_cfg.expected_outputs:
            guards.append(
                GuardSpec(
                    kind="file_exists",
                    name=f"expected_outputs({', '.join(state_cfg.expected_outputs)})",
                    paths=list(state_cfg.expected_outputs),
                    non_empty=True,
                    modified_since_state_entry=state_cfg.fresh_outputs,
                    fail_message=(
                        None
                        if state_cfg.fresh_outputs
                        else (
                            f"Required deliverable(s) for '{state_cfg.persona or state_cfg.name}' missing or empty: "
                            f"{', '.join(state_cfg.expected_outputs)}"
                        )
                    ),
                )
            )
        guards.extend(state_cfg.guards)
        return guards

    def _select_auto_transition(
        self,
        state_cfg: StateConfig,
        session: SessionState,
    ) -> tuple[TransitionConfig | None, list[GuardResult]]:
        """Pick the first forward transition whose guards pass (or sole candidate if 1 exists)."""
        candidates = [
            t
            for t in state_cfg.transitions
            if t.target not in (".SELF", ".BACK", ".PREVIOUS") and not t.bypass_state_guards
        ]
        if not candidates:
            raise InvalidTransitionError(
                f"State '{state_cfg.name}' has no forward transitions eligible for `flux next` / `.AUTO`."
            )
        if len(candidates) == 1:
            return candidates[0], []

        all_failures: list[GuardResult] = []
        for cand in candidates:
            provisional_dest, _ = self._resolve_target_name(
                cand.target,
                from_state=state_cfg.name,
                history=session.history,
            )
            guards_to_run = self._build_state_guards(state_cfg, session, cand.bypass_state_guards) + list(cand.guards)
            ctx = self._make_ctx(state_cfg.name, provisional_dest, session, attempt=1)
            results = [evaluate_guard(g, ctx) for g in guards_to_run]
            failed = [r for r in results if not r.passed]
            if not failed:
                return cand, results
            for f in failed:
                all_failures.append(
                    GuardResult(
                        f"{cand.action_id}:{f.guard_name}",
                        False,
                        f.message,
                        f.details,
                    )
                )
        return None, all_failures

    def step(
        self,
        target: str,
        expected_from_state: str | None = None,
        data_updates: dict[str, Any] | None = None,
        allow_implicit_back: bool = False,
        stateless: bool = False,
        dry_run: bool = False,
    ) -> StepOutcome:
        """Attempt a transition to `target` (or `.AUTO`), evaluating guardrails and persisting state."""
        t_start = time.monotonic()
        will_persist = not stateless and not dry_run

        with self._session_lock(enabled=will_persist):
            if stateless:
                from_state = self._resolve_alias(expected_from_state or self.cartridge.initial_state)
                if from_state not in self.cartridge.states:
                    raise StateNotFoundError(
                        f"The state '{from_state}' does not exist in the cartridge. Try creating the command again."
                    )
                session = SessionState(
                    cartridge_path=str(self.cartridge.source_path or ""),
                    current_state=from_state,
                    history=[],
                    data=copy.deepcopy(self.cartridge.initial_data),
                )
            else:
                loaded = self.load_session()
                if loaded is None:
                    session = self._init_session(persist_subcartridges=will_persist)
                else:
                    self._verify_session_constants(loaded)
                    session = copy.deepcopy(loaded) if dry_run else loaded

                if expected_from_state is not None:
                    resolved_expected = self._resolve_alias(expected_from_state)
                    if resolved_expected != session.current_state:
                        raise StateMismatchError(
                            f"State mismatch: session is currently in '{session.current_state}', "
                            f"but '{expected_from_state}' was specified. Run `flux status` or omit `-s`."
                        )

            from_state = session.current_state
            if from_state not in self.cartridge.states:
                raise StateNotFoundError(
                    f"The state '{from_state}' does not exist in the cartridge. Try creating the command again."
                )

            state_cfg = self.cartridge.states[from_state]

            # Delegate to active non-terminal sub-cartridge when target belongs to child or is .AUTO
            if state_cfg.subcartridge is not None:
                sub_spec = state_cfg.subcartridge
                sub_engine = self._subcartridge_engine(state_cfg)
                sub_sess = sub_engine.load_session()
                if sub_sess is None:
                    inputs = self._subcartridge_inputs(sub_spec, session.data, from_state)
                    sub_engine.start(reset=True, data_updates=inputs, persist=will_persist)
                    sub_sess = sub_engine.load_session()

                sub_cur = sub_sess.current_state if sub_sess else sub_engine.cartridge.initial_state
                sub_is_term = sub_engine.cartridge.states[sub_cur].terminal
                parent_match = None if target == ".AUTO" else self._find_transition(from_state, target)

                if not sub_is_term and parent_match is None:
                    sub_out = sub_engine.step(
                        target=target,
                        data_updates=data_updates,
                        allow_implicit_back=allow_implicit_back,
                        stateless=stateless,
                        dry_run=dry_run,
                    )
                    if sub_out.passed and sub_out.terminal:
                        self._sync_subcartridge_outputs(sub_spec, sub_out.data, session)
                        if will_persist:
                            self.save_session(session)
                        if state_cfg.auto_advance and not dry_run:
                            auto_out = self.step(
                                target=".AUTO",
                                stateless=stateless,
                                dry_run=dry_run,
                            )
                            auto_out.auto_steps = [f"{sub_engine.cartridge.name}:{sub_out.current_state}"] + auto_out.auto_steps
                            return auto_out

                    wrapped = StepOutcome(
                        passed=sub_out.passed,
                        from_state=from_state,
                        requested_target=target,
                        current_state=from_state,
                        persona=sub_out.persona or state_cfg.persona,
                        model=sub_out.model or state_cfg.model,
                        expected_outputs=sub_out.expected_outputs or self._resolved_outputs(state_cfg, session.data),
                        attempt=sub_out.attempt,
                        max_retries=sub_out.max_retries,
                        escalated=sub_out.escalated,
                        guard_results=sub_out.guard_results,
                        remediation_message=sub_out.remediation_message,
                        terminal=False,
                        dry_run=dry_run,
                        subcartridge_status=self._subcartridge_summary(state_cfg, session, persist_if_missing=False),
                        data=copy.deepcopy(session.data),
                    )
                    return self._finalize_outcome(session, wrapped, persist_subcartridges=False)

                if sub_is_term and sub_sess is not None:
                    self._sync_subcartridge_outputs(sub_spec, sub_sess.data, session)

            if data_updates:
                self._guard_constant_writes(data_updates)
                session.data.update(data_updates)

            # Resolve `.AUTO` (`flux next` / `flux check`)
            if target == ".AUTO":
                chosen_tr, branch_failures = self._select_auto_transition(state_cfg, session)
                if chosen_tr is None:
                    remediation = (
                        f"No outgoing transition from `{from_state}` satisfied its guardrails:\n\n"
                        + _format_guard_errors(branch_failures)
                    )
                    blocked_auto = StepOutcome(
                        passed=False,
                        from_state=from_state,
                        requested_target=".AUTO",
                        current_state=from_state,
                        persona=state_cfg.persona,
                        model=state_cfg.model,
                        expected_outputs=self._resolved_outputs(state_cfg, session.data),
                        guard_results=branch_failures,
                        remediation_message=remediation,
                        terminal=state_cfg.terminal,
                        dry_run=dry_run,
                        data=copy.deepcopy(session.data),
                    )
                    return self._finalize_outcome(session, blocked_auto)
                transition: TransitionConfig | None = chosen_tr
            else:
                transition = self._find_transition(from_state, target)

            if transition is None:
                if target in (".BACK", ".PREVIOUS") and allow_implicit_back:
                    transition = TransitionConfig(target=".BACK", when="Explicit rollback", bypass_state_guards=True)
                elif target in (".SELF", from_state):
                    transition = TransitionConfig(target=".SELF", when="Stay in current state", bypass_state_guards=True)
                else:
                    valid_list = ", ".join(t.action_id for t in state_cfg.transitions) or "(none)"
                    fallback_outcome = StepOutcome(
                        passed=False,
                        from_state=from_state,
                        requested_target=target,
                        current_state=from_state,
                        data=copy.deepcopy(session.data),
                    )
                    self._finalize_outcome(session, fallback_outcome)
                    raise InvalidTransitionError(
                        f"The state '{target}' is not a valid transition from '{from_state}'. "
                        f"Valid transitions: {valid_list}.\n\n"
                        f"Please let the user know this was not a valid transition.\n\n{fallback_outcome.rendered_output}"
                    )

            provisional_dest, provisional_history = self._resolve_target_name(
                transition.target,
                from_state=from_state,
                history=session.history,
            )

            guards_to_run = (
                self._build_state_guards(state_cfg, session, transition.bypass_state_guards)
                + list(transition.guards)
            )
            attempt_key = f"{from_state}->{transition.action_id}"
            next_attempt = session.attempts.get(attempt_key, 0) + 1

            guard_ctx = self._make_ctx(from_state, provisional_dest, session, attempt=next_attempt)
            guard_results: list[GuardResult] = [evaluate_guard(g, guard_ctx) for g in guards_to_run]
            failed_guards = [r for r in guard_results if not r.passed]
            elapsed_ms = int((time.monotonic() - t_start) * 1000)

            if dry_run:
                remediation_msg = ""
                if failed_guards:
                    policy_dr: FailurePolicy = transition.failure_policy or state_cfg.failure_policy
                    remediation_msg = self._build_remediation_message(
                        policy=policy_dr,
                        escalated=False,
                        failed_guards=failed_guards,
                        from_state=from_state,
                        requested_target=transition.action_id,
                        resolved_state=from_state,
                        attempt=next_attempt,
                        previous_state=session.history[-1] if session.history else self.cartridge.initial_state,
                        data=session.data,
                    )
                dr_outcome = StepOutcome(
                    passed=not bool(failed_guards),
                    from_state=from_state,
                    requested_target=transition.action_id,
                    current_state=from_state,
                    persona=state_cfg.persona,
                    model=state_cfg.model,
                    expected_outputs=self._resolved_outputs(state_cfg, session.data),
                    attempt=session.attempts.get(attempt_key, 0),
                    max_retries=(transition.failure_policy or state_cfg.failure_policy).max_retries,
                    guard_results=guard_results,
                    remediation_message=remediation_msg,
                    terminal=state_cfg.terminal,
                    dry_run=True,
                    data=copy.deepcopy(session.data),
                )
                return self._finalize_outcome(session, dr_outcome)

            if not failed_guards:
                exit_ctx = self._make_ctx(from_state, provisional_dest, session, attempt=next_attempt)
                for hook in state_cfg.on_exit:
                    session.data = self._run_hook_spec(hook, session.data, exit_ctx)
                    exit_ctx.data = session.data

                session.attempts.pop(attempt_key, None)
                session.last_errors = []
                session.history = provisional_history
                session.current_state = provisional_dest

                hook_fail_msg: str | None = None
                try:
                    self._enter_state(session, provisional_dest, persist_subcartridges=will_persist)
                except HookExecutionError as exc:
                    hook_fail_msg = str(exc)
                    session.last_errors = [hook_fail_msg]

                session.step_count += 1
                self._append_audit_entry(
                    session,
                    AuditEntry(
                        timestamp=_utc_now(),
                        from_state=from_state,
                        requested_target=target,
                        resolved_state=provisional_dest,
                        passed=hook_fail_msg is None,
                        attempt=next_attempt,
                        errors=[hook_fail_msg] if hook_fail_msg else [],
                        duration_ms=elapsed_ms,
                    ),
                    persist=will_persist,
                )
                if will_persist:
                    self.save_session(session)

                dest_cfg = self.cartridge.states[provisional_dest]
                if hook_fail_msg is not None:
                    hook_out = StepOutcome(
                        passed=False,
                        from_state=from_state,
                        requested_target=target,
                        current_state=provisional_dest,
                        persona=dest_cfg.persona,
                        model=dest_cfg.model,
                        expected_outputs=self._resolved_outputs(dest_cfg, session.data),
                        attempt=1,
                        guard_results=[GuardResult("state_entry_hook", False, hook_fail_msg)],
                        remediation_message=hook_fail_msg,
                        terminal=dest_cfg.terminal,
                        data=copy.deepcopy(session.data),
                    )
                    return self._finalize_outcome(session, hook_out, persist_subcartridges=will_persist)

                # Chain deterministic `auto_advance: true` states (up to MAX_AUTO_ADVANCE_STEPS)
                auto_chain: list[str] = []
                cur_cfg = dest_cfg
                while (
                    cur_cfg.auto_advance
                    and not cur_cfg.terminal
                    and len(auto_chain) < MAX_AUTO_ADVANCE_STEPS
                ):
                    auto_from = session.current_state
                    chained = self.step(
                        target=".AUTO",
                        stateless=stateless,
                        dry_run=False,
                    )
                    auto_chain.append(auto_from)
                    if not chained.passed:
                        chained.from_state = from_state
                        chained.auto_steps = auto_chain + [s for s in chained.auto_steps if s not in auto_chain]
                        return chained
                    chained.from_state = from_state
                    chained.requested_target = target
                    chained.auto_steps = auto_chain + [s for s in chained.auto_steps if s not in auto_chain]
                    return chained

                outcome = StepOutcome(
                    passed=True,
                    from_state=from_state,
                    requested_target=target,
                    current_state=provisional_dest,
                    persona=dest_cfg.persona,
                    model=dest_cfg.model,
                    expected_outputs=self._resolved_outputs(dest_cfg, session.data),
                    attempt=next_attempt,
                    guard_results=guard_results,
                    terminal=dest_cfg.terminal,
                    data=copy.deepcopy(session.data),
                )
                return self._finalize_outcome(session, outcome, persist_subcartridges=will_persist)

            # Guardrails failed -> run on_fail_hooks, apply failure routing & predetermined prompt
            fail_hook_ctx = self._make_ctx(from_state, provisional_dest, session, attempt=next_attempt)
            for hook in state_cfg.on_fail_hooks:
                try:
                    session.data = self._run_hook_spec(hook, session.data, fail_hook_ctx)
                    fail_hook_ctx.data = session.data
                except HookExecutionError:
                    pass

            policy: FailurePolicy = transition.failure_policy or state_cfg.failure_policy
            escalated = (
                policy.max_retries is not None
                and next_attempt >= policy.max_retries
            )

            raw_fail_target = (
                (policy.on_max_retries or policy.on_fail)
                if escalated
                else policy.on_fail
            )
            previous_state_hint = session.history[-1] if session.history else self.cartridge.initial_state

            resolved_fail_state, fail_history = self._resolve_target_name(
                raw_fail_target,
                from_state=from_state,
                history=session.history,
                fallback_if_empty_history=self.cartridge.initial_state,
            )

            if escalated or resolved_fail_state != from_state:
                session.attempts.pop(attempt_key, None)
            else:
                session.attempts[attempt_key] = next_attempt

            error_summaries = [f"{g.guard_name}: {g.message}" for g in failed_guards]
            session.last_errors = error_summaries
            session.history = fail_history
            session.current_state = resolved_fail_state
            if resolved_fail_state != from_state:
                self._enter_state(session, resolved_fail_state, persist_subcartridges=will_persist)
            session.step_count += 1
            self._append_audit_entry(
                session,
                AuditEntry(
                    timestamp=_utc_now(),
                    from_state=from_state,
                    requested_target=target,
                    resolved_state=resolved_fail_state,
                    passed=False,
                    attempt=next_attempt,
                    errors=error_summaries,
                    duration_ms=elapsed_ms,
                ),
                persist=will_persist,
            )
            if will_persist:
                self.save_session(session)

            remediation = self._build_remediation_message(
                policy=policy,
                escalated=escalated,
                failed_guards=failed_guards,
                from_state=from_state,
                requested_target=transition.action_id,
                resolved_state=resolved_fail_state,
                attempt=next_attempt,
                previous_state=previous_state_hint,
                data=session.data,
            )

            fail_dest_cfg = self.cartridge.states[resolved_fail_state]
            outcome = StepOutcome(
                passed=False,
                from_state=from_state,
                requested_target=target,
                current_state=resolved_fail_state,
                persona=fail_dest_cfg.persona,
                model=fail_dest_cfg.model,
                expected_outputs=self._resolved_outputs(fail_dest_cfg, session.data),
                attempt=next_attempt,
                max_retries=policy.max_retries,
                escalated=escalated,
                guard_results=guard_results,
                remediation_message=remediation,
                terminal=fail_dest_cfg.terminal,
                data=copy.deepcopy(session.data),
            )
            return self._finalize_outcome(session, outcome, persist_subcartridges=will_persist)
