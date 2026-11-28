"""Core data models for Flux Player v3.1."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

SPECIAL_TARGETS = frozenset({".SELF", ".BACK", ".PREVIOUS", ".AUTO"})

GuardKind = Literal[
    "command",
    "file_exists",
    "file_contains",
    "file_not_contains",
    "json_valid",
    "yaml_valid",
    "data_has",
    "callable",
]

PromptValue = str | Callable[..., str]
BeforeHook = Callable[..., dict[str, Any] | None]


@dataclass
class ConstantSpec:
    """Compile-time cartridge constant specification (`constants:` schema)."""

    name: str
    default: Any = None
    description: str = ""
    choices: list[Any] = field(default_factory=list)


@dataclass
class GuardContext:
    """Runtime context passed into Python callable guards and lifecycle hooks."""

    state: str
    target: str
    data: dict[str, Any]
    history: list[str]
    attempt: int
    working_dir: Path
    cartridge_dir: Path | None = None
    state_entered_at: float | None = None
    entry_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    constants: dict[str, Any] = field(default_factory=dict)


@dataclass
class GuardSpec:
    """Declarative or programmatic guardrail specification."""

    kind: GuardKind
    name: str = ""
    command: str | None = None
    cwd: str | None = None
    timeout: float = 60.0
    expect_exit_code: int = 0
    paths: list[str] = field(default_factory=list)
    non_empty: bool = False
    pattern: str | None = None
    regex: bool = False
    required_keys: list[str] = field(default_factory=list)
    expected_values: dict[str, Any] = field(default_factory=dict)
    func: Callable[..., Any] | None = None
    fail_message: str | None = None
    newer_than: list[str] = field(default_factory=list)
    modified_since_state_entry: bool = False


@dataclass
class GuardResult:
    """Result of evaluating a single GuardSpec."""

    guard_name: str
    passed: bool
    message: str = ""
    details: str = ""


@dataclass
class HookSpec:
    """Lifecycle or state action hook (callable or shell command)."""

    name: str = ""
    command: str | None = None
    cwd: str | None = None
    timeout: float = 60.0
    parse_json_data: bool = False
    func: Callable[..., Any] | None = None


@dataclass
class SubcartridgeSpec:
    """Nested child Flux cartridge specification attached to a parent state."""

    path: str
    state_file: str | None = None
    data_in: dict[str, Any] = field(default_factory=dict)
    data_out: list[str] = field(default_factory=list)
    constants: dict[str, Any] = field(default_factory=dict)
    inherit_constants: bool = True
    inherit_data: bool = True
    reset_on_enter: bool = True


@dataclass
class WorkerSpec:
    """Provider-neutral subagent/worker dispatch envelope for orchestrators."""

    provider: str | None = None
    model: str | None = None
    models: dict[str, str] = field(default_factory=dict)
    stateless: bool = False
    max_turns: int | None = None
    max_parallel: int | None = None
    context_files: list[str] = field(default_factory=list)
    disallowed_globs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.provider is not None:
            payload["provider"] = self.provider
        if self.model is not None:
            payload["model"] = self.model
        if self.models:
            payload["models"] = dict(self.models)
        if self.stateless:
            payload["stateless"] = True
        if self.max_turns is not None:
            payload["max_turns"] = self.max_turns
        if self.max_parallel is not None:
            payload["max_parallel"] = self.max_parallel
        if self.context_files:
            payload["context_files"] = list(self.context_files)
        if self.disallowed_globs:
            payload["disallowed_globs"] = list(self.disallowed_globs)
        return payload


@dataclass
class FailurePolicy:
    """Routing and remediation instructions when guardrails fail."""

    on_fail: str = ".SELF"
    fail_prompt: PromptValue | None = None
    max_retries: int | None = None
    on_max_retries: str | None = None
    max_retries_prompt: PromptValue | None = None


@dataclass
class TransitionConfig:
    """Allowed state transition and its associated guardrails."""

    target: str
    id: str | None = None
    when: str = ""
    guards: list[GuardSpec] = field(default_factory=list)
    failure_policy: FailurePolicy | None = None
    bypass_state_guards: bool = False

    @property
    def action_id(self) -> str:
        return self.id or self.target


@dataclass
class StateConfig:
    """Single state definition in a Flux cartridge."""

    name: str
    prompt: PromptValue = ""
    persona: str | None = None
    model: str | None = None
    models: dict[str, str] = field(default_factory=dict)
    role: str | None = None
    expected_outputs: list[str] = field(default_factory=list)
    fresh_outputs: bool = False
    transitions: list[TransitionConfig] = field(default_factory=list)
    guards: list[GuardSpec] = field(default_factory=list)
    failure_policy: FailurePolicy = field(default_factory=FailurePolicy)
    before: BeforeHook | None = None
    on_enter: list[HookSpec] = field(default_factory=list)
    run: list[HookSpec] = field(default_factory=list)
    on_exit: list[HookSpec] = field(default_factory=list)
    on_fail_hooks: list[HookSpec] = field(default_factory=list)
    subcartridge: SubcartridgeSpec | None = None
    worker: WorkerSpec | None = None
    auto_advance: bool = False
    terminal: bool = False


@dataclass
class Cartridge:
    """Normalized representation of a Flux workflow (v3 or legacy v2)."""

    name: str
    states: dict[str, StateConfig]
    description: str = ""
    role: str = ""
    initial_state: str = "START"
    initial_data: dict[str, Any] = field(default_factory=dict)
    constants: dict[str, Any] = field(default_factory=dict)
    constant_specs: dict[str, ConstantSpec] = field(default_factory=dict)
    state_aliases: dict[str, str] = field(default_factory=dict)
    model_provider: str | None = None
    provider_models: dict[str, dict[str, str]] = field(default_factory=dict)
    source_path: Path | None = None
    schema_version: str = "3.0"


@dataclass
class AuditEntry:
    """Single transition or operator event recorded in the session audit log."""

    timestamp: str
    from_state: str
    requested_target: str
    resolved_state: str
    passed: bool
    attempt: int = 0
    errors: list[str] = field(default_factory=list)
    event: str = "step"
    note: str = ""
    duration_ms: int | None = None
    cartridge: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "timestamp": self.timestamp,
            "event": self.event,
            "from_state": self.from_state,
            "requested_target": self.requested_target,
            "resolved_state": self.resolved_state,
            "passed": self.passed,
            "attempt": self.attempt,
            "errors": list(self.errors),
        }
        if self.note:
            payload["note"] = self.note
        if self.duration_ms is not None:
            payload["duration_ms"] = self.duration_ms
        if self.cartridge:
            payload["cartridge"] = self.cartridge
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AuditEntry:
        dur = raw.get("duration_ms")
        return cls(
            timestamp=str(raw.get("timestamp", "")),
            from_state=str(raw.get("from_state", "")),
            requested_target=str(raw.get("requested_target", "")),
            resolved_state=str(raw.get("resolved_state", "")),
            passed=bool(raw.get("passed", True)),
            attempt=int(raw.get("attempt", 0)),
            errors=[str(e) for e in raw.get("errors", [])],
            event=str(raw.get("event", "step")),
            note=str(raw.get("note", "")),
            duration_ms=int(dur) if dur is not None else None,
            cartridge=str(raw.get("cartridge", "")),
        )


@dataclass
class SessionState:
    """Persisted runtime session stored at .flux/state.json."""

    cartridge_path: str
    current_state: str
    history: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    constants: dict[str, Any] = field(default_factory=dict)
    attempts: dict[str, int] = field(default_factory=dict)
    step_count: int = 0
    last_errors: list[str] = field(default_factory=list)
    audit_log: list[AuditEntry] = field(default_factory=list)
    state_entered_at: float | None = None
    entry_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_worker: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "cartridge_path": self.cartridge_path,
            "current_state": self.current_state,
            "history": list(self.history),
            "data": dict(self.data),
            "attempts": dict(self.attempts),
            "step_count": self.step_count,
            "last_errors": list(self.last_errors),
            "audit_log": [entry.to_dict() for entry in self.audit_log[-50:]],
        }
        if self.constants:
            payload["constants"] = dict(self.constants)
        if self.state_entered_at is not None:
            payload["state_entered_at"] = self.state_entered_at
        if self.entry_snapshots:
            payload["entry_snapshots"] = dict(self.entry_snapshots)
        if self.active_worker is not None:
            payload["active_worker"] = dict(self.active_worker)
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SessionState:
        entered_raw = raw.get("state_entered_at")
        snaps_raw = raw.get("entry_snapshots")
        worker_raw = raw.get("active_worker")
        consts_raw = raw.get("constants")
        return cls(
            cartridge_path=str(raw.get("cartridge_path", "")),
            current_state=str(raw.get("current_state", "START")),
            history=[str(s) for s in raw.get("history", [])],
            data=dict(raw.get("data", {})),
            constants=dict(consts_raw) if isinstance(consts_raw, dict) else {},
            attempts={str(k): int(v) for k, v in raw.get("attempts", {}).items()},
            step_count=int(raw.get("step_count", 0)),
            last_errors=[str(e) for e in raw.get("last_errors", [])],
            audit_log=[AuditEntry.from_dict(e) for e in raw.get("audit_log", [])],
            state_entered_at=float(entered_raw) if entered_raw is not None else None,
            entry_snapshots=dict(snaps_raw) if isinstance(snaps_raw, dict) else {},
            active_worker=dict(worker_raw) if isinstance(worker_raw, dict) else None,
        )


@dataclass
class StepOutcome:
    """Result of starting a session, checking guards, or executing a state transition."""

    passed: bool
    from_state: str
    requested_target: str
    current_state: str
    persona: str | None = None
    model: str | None = None
    models: dict[str, str] = field(default_factory=dict)
    expected_outputs: list[str] = field(default_factory=list)
    attempt: int = 0
    max_retries: int | None = None
    escalated: bool = False
    guard_results: list[GuardResult] = field(default_factory=list)
    remediation_message: str = ""
    rendered_output: str = ""
    raw_prompt: str = ""
    terminal: bool = False
    dry_run: bool = False
    auto_steps: list[str] = field(default_factory=list)
    worker: dict[str, Any] | None = None
    subcartridge_status: dict[str, Any] | None = None
    data: dict[str, Any] = field(default_factory=dict)
    constants: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "passed": self.passed,
            "from_state": self.from_state,
            "requested_target": self.requested_target,
            "current_state": self.current_state,
            "persona": self.persona,
            "model": self.model,
            "expected_outputs": list(self.expected_outputs),
            "attempt": self.attempt,
            "max_retries": self.max_retries,
            "escalated": self.escalated,
            "terminal": self.terminal,
            "dry_run": self.dry_run,
            "remediation_message": self.remediation_message,
            "guards": [
                {
                    "name": g.guard_name,
                    "passed": g.passed,
                    "message": g.message,
                    "details": g.details,
                }
                for g in self.guard_results
            ],
            "data": dict(self.data),
            "prompt": self.rendered_output,
            "raw_prompt": self.raw_prompt,
        }
        if self.constants:
            payload["constants"] = dict(self.constants)
        if self.models:
            payload["models"] = dict(self.models)
        if self.auto_steps:
            payload["auto_steps"] = list(self.auto_steps)
        if self.worker:
            payload["worker"] = dict(self.worker)
        if self.subcartridge_status:
            payload["subcartridge"] = dict(self.subcartridge_status)
        return payload
