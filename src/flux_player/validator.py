"""Static graph, sub-cartridge, placeholder, and guardrail configuration linter for Flux cartridges."""

from __future__ import annotations

import contextlib
import copy
import inspect
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from flux_player.loader import CartridgeLoadError, load_cartridge
from flux_player.models import SPECIAL_TARGETS, Cartridge, FailurePolicy, GuardSpec, HookSpec
from flux_player.renderer import extract_template_placeholders

Severity = Literal["error", "warning"]

BUILTIN_TEMPLATE_VARS = frozenset(
    {
        "state",
        "from_state",
        "target",
        "attempt",
        "max_retries",
        "errors",
        "previous_state",
        "step_count",
        "data",
        "cartridge_dir",
        "working_dir",
        "constants",
    }
)


@dataclass
class ValidationIssue:
    """Single lint finding on a Cartridge."""

    severity: Severity
    message: str
    state: str | None = None

    def format(self) -> str:
        prefix = "ERROR" if self.severity == "error" else "WARN"
        loc = f" [{self.state}]" if self.state else ""
        return f"{prefix}{loc}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "state": self.state,
            "message": self.message,
        }


def _collect_known_data_keys(cartridge: Cartridge) -> set[str]:
    known: set[str] = set(BUILTIN_TEMPLATE_VARS)
    sample_data = copy.deepcopy(cartridge.initial_data)
    known.update(str(k) for k in sample_data)
    known.update(str(k) for k in cartridge.constants)
    known.update(str(k) for k in cartridge.constant_specs)

    for state in cartridge.states.values():
        if callable(state.before):
            with contextlib.suppress(Exception):
                sig = inspect.signature(state.before)
                params = list(sig.parameters.values())
                if len(params) == 1 and params[0].name != "ctx":
                    res = state.before(copy.deepcopy(sample_data))
                    if isinstance(res, dict):
                        known.update(str(k) for k in res)
                        sample_data.update(res)
        for tr in state.transitions:
            for g in tr.guards:
                if g.kind == "data_has":
                    for k in g.required_keys:
                        known.add(k.split(".", 1)[0])
                    for k in g.expected_values:
                        known.add(k.split(".", 1)[0])
    return known


def _check_placeholders(
    text: str | None,
    known_keys: set[str],
    state_name: str,
    field_label: str,
    issues: list[ValidationIssue],
) -> None:
    if not text:
        return
    for expr in extract_template_placeholders(text):
        root = expr.split(".", 1)[0]
        if root not in known_keys:
            issues.append(
                ValidationIssue(
                    "warning",
                    f"{field_label} references undeclared placeholder '{{{expr}}}' (not found in `initial_data`).",
                    state_name,
                )
            )


def _validate_hook(hook: HookSpec, state_name: str, known_keys: set[str], issues: list[ValidationIssue]) -> None:
    if hook.timeout <= 0:
        issues.append(
            ValidationIssue("error", f"Hook '{hook.name}' has non-positive timeout ({hook.timeout}).", state_name)
        )
    if hook.command is not None and not hook.command.strip():
        issues.append(
            ValidationIssue("error", f"Hook '{hook.name}' has an empty command.", state_name)
        )
    _check_placeholders(hook.command, known_keys, state_name, f"Hook '{hook.name}'", issues)


def _validate_guard(
    guard: GuardSpec,
    state_name: str,
    known_keys: set[str],
    issues: list[ValidationIssue],
) -> None:
    if guard.timeout <= 0:
        issues.append(
            ValidationIssue("error", f"Guard '{guard.name}' has non-positive timeout ({guard.timeout}).", state_name)
        )

    if guard.kind == "command":
        if not guard.command or not guard.command.strip():
            issues.append(
                ValidationIssue("error", f"Command guard '{guard.name}' is missing a non-empty `command`.", state_name)
            )
        _check_placeholders(guard.command, known_keys, state_name, f"Guard '{guard.name}' command", issues)
    elif guard.kind in ("file_exists", "json_valid", "yaml_valid"):
        if not guard.paths:
            issues.append(
                ValidationIssue("error", f"Guard '{guard.name}' ({guard.kind}) requires `path` or `paths`.", state_name)
            )
    elif guard.kind in ("file_contains", "file_not_contains"):
        if not guard.paths:
            issues.append(
                ValidationIssue("error", f"Guard '{guard.name}' ({guard.kind}) requires `path` or `paths`.", state_name)
            )
        if not guard.pattern:
            issues.append(
                ValidationIssue(
                    "error",
                    f"Guard '{guard.name}' ({guard.kind}) requires `pattern` (or `contains`/`not_contains`).",
                    state_name,
                )
            )
        elif guard.regex:
            try:
                re.compile(guard.pattern)
            except re.error as exc:
                issues.append(
                    ValidationIssue(
                        "error",
                        f"Guard '{guard.name}' has invalid regex '{guard.pattern}': {exc}",
                        state_name,
                    )
                )
    elif guard.kind == "data_has":
        if not guard.required_keys and not guard.expected_values:
            issues.append(
                ValidationIssue(
                    "error",
                    f"Guard '{guard.name}' (data_has) requires `required_keys` or `expected_values`.",
                    state_name,
                )
            )
    elif guard.kind == "callable" and not callable(guard.func):
        issues.append(
            ValidationIssue("error", f"Callable guard '{guard.name}' has no callable `func`.", state_name)
        )

    for p in guard.paths:
        _check_placeholders(p, known_keys, state_name, f"Guard '{guard.name}' path", issues)
    for p in guard.newer_than:
        _check_placeholders(p, known_keys, state_name, f"Guard '{guard.name}' newer_than", issues)


def _validate_failure_policy(
    policy: FailurePolicy,
    state_name: str,
    context_label: str,
    cartridge: Cartridge,
    issues: list[ValidationIssue],
) -> list[str]:
    referenced_states: list[str] = []

    if policy.on_fail not in SPECIAL_TARGETS:
        if policy.on_fail not in cartridge.states:
            issues.append(
                ValidationIssue(
                    "error",
                    f"{context_label} `on_fail` references unknown state '{policy.on_fail}'.",
                    state_name,
                )
            )
        else:
            referenced_states.append(policy.on_fail)

    if policy.max_retries is not None and policy.max_retries < 1:
        issues.append(
            ValidationIssue(
                "error",
                f"{context_label} `max_retries` must be >= 1, got {policy.max_retries}.",
                state_name,
            )
        )

    if policy.on_max_retries is not None:
        if policy.max_retries is None:
            issues.append(
                ValidationIssue(
                    "warning",
                    f"{context_label} sets `on_max_retries` ('{policy.on_max_retries}') without `max_retries`.",
                    state_name,
                )
            )
        if policy.on_max_retries not in SPECIAL_TARGETS:
            if policy.on_max_retries not in cartridge.states:
                issues.append(
                    ValidationIssue(
                        "error",
                        f"{context_label} `on_max_retries` references unknown state '{policy.on_max_retries}'.",
                        state_name,
                    )
                )
            else:
                referenced_states.append(policy.on_max_retries)

    return referenced_states


def validate_cartridge(
    cartridge: Cartridge,
    _visited_paths: set[Path] | None = None,
) -> list[ValidationIssue]:
    """Perform static validation over a Cartridge's graph, sub-cartridges, placeholders, and guards."""
    issues: list[ValidationIssue] = []
    visited_files = set(_visited_paths or set())
    if cartridge.source_path is not None:
        visited_files.add(cartridge.source_path.resolve())

    if not cartridge.states:
        issues.append(ValidationIssue("error", "Cartridge defines zero states."))
        return issues

    if cartridge.initial_state not in cartridge.states:
        issues.append(
            ValidationIssue(
                "error",
                f"Initial state '{cartridge.initial_state}' does not exist in cartridge states.",
            )
        )

    for old_name, new_name in cartridge.state_aliases.items():
        if old_name in cartridge.states:
            issues.append(
                ValidationIssue(
                    "warning",
                    f"`state_aliases` key '{old_name}' collides with an active state name.",
                    old_name,
                )
            )
        if new_name not in cartridge.states:
            issues.append(
                ValidationIssue(
                    "error",
                    f"`state_aliases['{old_name}']` targets unknown state '{new_name}'.",
                )
            )

    known_keys = _collect_known_data_keys(cartridge)
    adjacency: dict[str, set[str]] = {name: set() for name in cartridge.states}
    reverse_adjacency: dict[str, set[str]] = {name: set() for name in cartridge.states}

    for state_name, state in cartridge.states.items():
        for out_path in state.expected_outputs:
            _check_placeholders(out_path, known_keys, state_name, "expected_outputs", issues)

        for hook in (*state.on_enter, *state.run, *state.on_exit, *state.on_fail_hooks):
            _validate_hook(hook, state_name, known_keys, issues)

        if state.subcartridge is not None:
            base_dir = cartridge.source_path.parent if cartridge.source_path else Path.cwd()
            try:
                sub_consts = dict(state.subcartridge.constants) or None
                sub_cart = load_cartridge(
                    state.subcartridge.path,
                    base_dir=base_dir,
                    constants=sub_consts,
                    ignore_session_constants=True,
                )
                if sub_cart.source_path is None or sub_cart.source_path.resolve() not in visited_files:
                    sub_issues = validate_cartridge(sub_cart, _visited_paths=visited_files)
                    if not any(s.terminal for s in sub_cart.states.values()):
                        issues.append(
                            ValidationIssue(
                                "error",
                                f"Sub-cartridge '{state.subcartridge.path}' defines no `terminal: true` state (parent would never exit).",
                                state_name,
                            )
                        )
                    for si in sub_issues:
                        loc = f"{state_name} -> {si.state}" if si.state else state_name
                        issues.append(ValidationIssue(si.severity, f"(subcartridge) {si.message}", loc))
            except (FileNotFoundError, CartridgeLoadError) as exc:
                issues.append(
                    ValidationIssue(
                        "error",
                        f"Sub-cartridge '{state.subcartridge.path}' failed to load: {exc}",
                        state_name,
                    )
                )

        for guard in state.guards:
            _validate_guard(guard, state_name, known_keys, issues)

        for target in _validate_failure_policy(
            state.failure_policy, state_name, "State", cartridge, issues
        ):
            adjacency[state_name].add(target)
            reverse_adjacency[target].add(state_name)

        if not state.terminal and not state.transitions:
            issues.append(
                ValidationIssue(
                    "warning",
                    "Non-terminal state has no outgoing transitions (mark `terminal: true` if intentional).",
                    state_name,
                )
            )

        seen_action_ids: set[str] = set()
        for transition in state.transitions:
            action_id = transition.action_id
            if action_id in seen_action_ids and transition.id is not None:
                issues.append(
                    ValidationIssue(
                        "warning",
                        f"Duplicate transition id '{action_id}'.",
                        state_name,
                    )
                )
            seen_action_ids.add(action_id)

            if transition.target not in SPECIAL_TARGETS:
                if transition.target not in cartridge.states:
                    issues.append(
                        ValidationIssue(
                            "error",
                            f"Transition targets unknown state '{transition.target}'.",
                            state_name,
                        )
                    )
                else:
                    adjacency[state_name].add(transition.target)
                    reverse_adjacency[transition.target].add(state_name)

            for guard in transition.guards:
                _validate_guard(guard, state_name, known_keys, issues)

            if transition.failure_policy is not None:
                for target in _validate_failure_policy(
                    transition.failure_policy,
                    state_name,
                    f"Transition -> '{transition.target}'",
                    cartridge,
                    issues,
                ):
                    adjacency[state_name].add(target)
                    reverse_adjacency[target].add(state_name)

    # Reachability check via BFS from initial_state
    if cartridge.initial_state in cartridge.states:
        visited: set[str] = {cartridge.initial_state}
        queue: deque[str] = deque([cartridge.initial_state])
        while queue:
            current = queue.popleft()
            for neighbor in adjacency.get(current, ()):
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)

        for state_name in cartridge.states:
            if state_name not in visited:
                issues.append(
                    ValidationIssue(
                        "warning",
                        f"State '{state_name}' is unreachable from '{cartridge.initial_state}'.",
                        state_name,
                    )
                )

    # Terminal reachability check (only when cartridge declares >= 1 terminal state;
    # states with `.BACK`/`.PREVIOUS` transitions can return to callers so treat `.BACK` edges leniently)
    terminal_states = [name for name, st in cartridge.states.items() if st.terminal]
    if terminal_states:
        can_reach_terminal: set[str] = set(terminal_states)
        rqueue: deque[str] = deque(terminal_states)
        while rqueue:
            cur = rqueue.popleft()
            for pred in reverse_adjacency.get(cur, ()):
                if pred not in can_reach_terminal:
                    can_reach_terminal.add(pred)
                    rqueue.append(pred)

        for state_name, st in cartridge.states.items():
            has_back = any(t.target in (".BACK", ".PREVIOUS") for t in st.transitions)
            if not st.terminal and not has_back and state_name not in can_reach_terminal:
                issues.append(
                    ValidationIssue(
                        "warning",
                        f"State '{state_name}' has no forward path to any `terminal: true` state.",
                        state_name,
                    )
                )

    return issues


def has_validation_errors(issues: list[ValidationIssue], strict: bool = False) -> bool:
    if strict:
        return len(issues) > 0
    return any(issue.severity == "error" for issue in issues)
