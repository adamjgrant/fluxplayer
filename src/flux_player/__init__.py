"""Flux Player v3.2 — Deterministic state-machine guardrails for LLM coding agents."""

from flux_player.engine import (
    ConstantMutationError,
    FluxEngine,
    FluxError,
    HookExecutionError,
    InvalidTransitionError,
    StateMismatchError,
    StateNotFoundError,
)
from flux_player.guards import evaluate_guard, snapshot_file_metadata
from flux_player.loader import (
    CartridgeLoadError,
    export_python_to_yaml,
    load_cartridge,
    normalize_cartridge,
    resolve_cartridge_path,
)
from flux_player.models import (
    AuditEntry,
    Cartridge,
    ConstantSpec,
    FailurePolicy,
    GuardContext,
    GuardResult,
    GuardSpec,
    HookSpec,
    SessionState,
    StateConfig,
    StepOutcome,
    SubcartridgeSpec,
    TransitionConfig,
    WorkerSpec,
)
from flux_player.renderer import (
    render_agent_guide,
    render_mermaid,
    render_raw_prompt,
    render_step_output,
)
from flux_player.validator import ValidationIssue, has_validation_errors, validate_cartridge

__version__ = "3.2.0"

__all__ = [
    "AuditEntry",
    "Cartridge",
    "CartridgeLoadError",
    "ConstantMutationError",
    "ConstantSpec",
    "FailurePolicy",
    "FluxEngine",
    "FluxError",
    "GuardContext",
    "GuardResult",
    "GuardSpec",
    "HookExecutionError",
    "HookSpec",
    "InvalidTransitionError",
    "SessionState",
    "StateConfig",
    "StateMismatchError",
    "StateNotFoundError",
    "StepOutcome",
    "SubcartridgeSpec",
    "TransitionConfig",
    "ValidationIssue",
    "WorkerSpec",
    "__version__",
    "evaluate_guard",
    "export_python_to_yaml",
    "has_validation_errors",
    "load_cartridge",
    "normalize_cartridge",
    "render_agent_guide",
    "render_mermaid",
    "render_raw_prompt",
    "render_step_output",
    "resolve_cartridge_path",
    "snapshot_file_metadata",
    "validate_cartridge",
]
