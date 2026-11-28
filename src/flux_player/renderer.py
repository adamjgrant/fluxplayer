"""Prompt formatting, safe template interpolation, Mermaid graphs, and agent guides."""

from __future__ import annotations

import contextlib
import inspect
import re
from pathlib import Path
from typing import Any, Literal

from flux_player.loader import load_cartridge
from flux_player.models import (
    Cartridge,
    GuardContext,
    PromptValue,
    SessionState,
    StateConfig,
    StepOutcome,
    TransitionConfig,
)

RenderStyle = Literal["agent", "legacy"]

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_.]*)\}")
_ANTHROPIC_TIER_NAMES = frozenset({"opus", "sonnet", "haiku"})
_GEMINI_TIER_NAMES = frozenset({"argon", "neon", "hydrogen"})


def extract_template_placeholders(text: str) -> list[str]:
    """Return all `{identifier}` or `{a.b}` placeholder expressions in `text`."""
    return [m.group(1) for m in _PLACEHOLDER_RE.finditer(text)]


def _resolve_placeholder(expr: str, namespace: dict[str, Any]) -> tuple[bool, Any]:
    parts = expr.split(".")
    current: Any = namespace
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return False, None
    return True, current


def render_template_value(
    template: PromptValue,
    data: dict[str, Any] | None = None,
    extra_vars: dict[str, Any] | None = None,
    ctx: GuardContext | None = None,
) -> str:
    """Safely evaluate a callable or interpolate `{var}` / `{data.key}` placeholders.

    Leaves unknown `{...}` blocks (such as JSON examples or code blocks) untouched.
    """
    safe_data = data if data is not None else {}
    if callable(template):
        sig = inspect.signature(template)
        params = list(sig.parameters.values())
        if not params:
            result = template()
        elif len(params) == 1 and params[0].name == "ctx" and ctx is not None:
            result = template(ctx)
        elif len(params) == 1:
            result = template(safe_data)
        else:
            result = template(safe_data, ctx)
        return "" if result is None else str(result)

    namespace: dict[str, Any] = {**safe_data, "data": safe_data}
    if extra_vars:
        namespace.update(extra_vars)

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        found, value = _resolve_placeholder(key, namespace)
        if not found:
            return match.group(0)
        return "" if value is None else str(value)

    return _PLACEHOLDER_RE.sub(_replace, str(template))


def _effective_role(cartridge: Cartridge, state_cfg: StateConfig) -> str:
    if state_cfg.role:
        return state_cfg.role
    return cartridge.role


def _format_model_requirement(cartridge: Cartridge, state_cfg: StateConfig) -> str | None:
    if not state_cfg.model:
        return None
    provider = (
        (state_cfg.worker.provider if state_cfg.worker and state_cfg.worker.provider else None)
        or cartridge.model_provider
    )
    model_lower = state_cfg.model.lower()
    if provider:
        prov_low = provider.lower()
        if prov_low in ("anthropic", "claude"):
            label = "Required Anthropic Model"
        elif prov_low in ("gemini", "google"):
            label = "Required Gemini Model"
        elif prov_low in ("neutral", "any", "generic"):
            label = "Required Model"
        else:
            label = f"Required {provider.title()} Model"
    elif model_lower in _ANTHROPIC_TIER_NAMES or model_lower.startswith("claude"):
        label = "Required Anthropic Model"
    elif model_lower in _GEMINI_TIER_NAMES or model_lower.startswith("gemini"):
        label = "Required Gemini Model"
    else:
        label = "Required Model"

    alt_pairs = [
        f"{pk}=`{mv}`"
        for pk, mv in state_cfg.models.items()
        if mv != state_cfg.model and (not provider or pk != provider.lower())
    ]
    alt_suffix = f"; alternatives: {', '.join(alt_pairs)}" if alt_pairs else ""

    return (
        f"**{label}:** `{state_cfg.model}` "
        f'(MUST dispatch worker/subagent with `model: "{state_cfg.model}"`{alt_suffix})'
    )


def _format_worker_policy(
    state_cfg: StateConfig,
    data: dict[str, Any],
    extra_vars: dict[str, Any],
) -> str | None:
    w = state_cfg.worker
    if w is None:
        return None
    bits: list[str] = []
    if w.stateless:
        bits.append("stateless 1-turn" if w.max_turns in (None, 1) else f"stateless (<= {w.max_turns} turns)")
    elif w.max_turns is not None:
        bits.append(f"<= {w.max_turns} turns")
    if w.max_parallel is not None:
        bits.append(f"max_parallel={w.max_parallel}")
    if w.context_files:
        files = [render_template_value(f, data=data, extra_vars=extra_vars) for f in w.context_files]
        bits.append("context_files=[" + ", ".join(f"`{f}`" for f in files) + "]")
    if w.disallowed_globs:
        bits.append("forbid_read=[" + ", ".join(f"`{g}`" for g in w.disallowed_globs) + "]")
    if not bits:
        return None
    return "**Worker Dispatch Policy:** " + " | ".join(bits)


def _format_transition_line(
    transition: TransitionConfig,
    cartridge_flag: str = "",
) -> str:
    cmd = f"flux step {transition.action_id}{cartridge_flag}"
    when_clause = f" — {transition.when}" if transition.when else ""
    if transition.guards:
        guard_names = ", ".join(f"`{g.name}`" for g in transition.guards)
        guard_clause = f" *(checks: {guard_names})*"
    else:
        guard_clause = ""
    return f"- `{cmd}`{when_clause}{guard_clause}"


def render_raw_prompt(
    cartridge: Cartridge,
    session: SessionState,
    outcome: StepOutcome,
    extra_vars: dict[str, Any] | None = None,
    ctx: GuardContext | None = None,
) -> str:
    """Render clean worker-only instructions (free of outer Flux transition chrome)."""
    sub = outcome.subcartridge_status
    if sub and not sub.get("terminal") and sub.get("raw_prompt"):
        return str(sub["raw_prompt"]).strip()

    state_cfg = cartridge.states[outcome.current_state]
    merged_extra = {
        "state": outcome.current_state,
        "step_count": session.step_count,
        "previous_state": session.history[-1] if session.history else "",
    }
    if extra_vars:
        merged_extra.update(extra_vars)

    inner_prompt = render_template_value(
        state_cfg.prompt,
        data=session.data,
        extra_vars=merged_extra,
        ctx=ctx,
    ).strip()

    parts: list[str] = []
    if not outcome.passed and outcome.remediation_message:
        parts.append(f"## Required Remediation\n\n{outcome.remediation_message}")
    if inner_prompt:
        parts.append(inner_prompt)
    return "\n\n".join(parts).strip()


def render_step_output(
    cartridge: Cartridge,
    session: SessionState,
    outcome: StepOutcome,
    first_run: bool = False,
    style: RenderStyle = "agent",
    extra_vars: dict[str, Any] | None = None,
    ctx: GuardContext | None = None,
) -> str:
    """Render structured instructions for the active state."""
    state_cfg = cartridge.states[outcome.current_state]
    role = _effective_role(cartridge, state_cfg)
    merged_extra = {
        "state": outcome.current_state,
        "step_count": session.step_count,
        "previous_state": session.history[-1] if session.history else "",
    }
    if extra_vars:
        merged_extra.update(extra_vars)

    inner_prompt = render_template_value(
        state_cfg.prompt,
        data=session.data,
        extra_vars=merged_extra,
        ctx=ctx,
    ).strip()

    if style == "legacy":
        return _render_legacy_output(
            cartridge=cartridge,
            state_cfg=state_cfg,
            role=role,
            inner_prompt=inner_prompt,
            outcome=outcome,
            session=session,
            first_run=first_run,
        )

    sections: list[str] = []

    # 1. Header Banner
    if outcome.dry_run:
        check_tag = "PASSED" if outcome.passed else "BLOCKED"
        sections.append(
            f"# FLUX CHECK {check_tag} (Dry Run) — STATE: `{outcome.from_state}` -> `{outcome.requested_target}`"
        )
    elif not outcome.passed:
        status_tag = "ESCALATED" if outcome.escalated else "BLOCKED"
        retry_tag = (
            f" | Attempt {outcome.attempt}/{outcome.max_retries}"
            if outcome.max_retries is not None
            else f" | Attempt {outcome.attempt}"
        )
        sections.append(
            f"# FLUX GUARDRAIL {status_tag} — CURRENT STATE: `{outcome.current_state}`{retry_tag}"
        )
    elif outcome.terminal:
        sections.append(f"# FLUX STATE: `{outcome.current_state}` (Terminal | Step {session.step_count})")
    else:
        sections.append(f"# FLUX STATE: `{outcome.current_state}` (Step {session.step_count})")

    # 2. Metadata context (Persona, Model, Worker Policy, Role, Expected Outputs, History)
    meta_lines: list[str] = []
    if state_cfg.persona:
        meta_lines.append(f"**Virtual Persona:** {state_cfg.persona}")
    model_line = _format_model_requirement(cartridge, state_cfg)
    if model_line:
        meta_lines.append(model_line)
    if cartridge.constants:
        const_fmt = ", ".join(f"`{k}={v!r}`" for k, v in cartridge.constants.items())
        meta_lines.append(f"**Locked Constants:** {const_fmt}")
    worker_line = _format_worker_policy(state_cfg, session.data, merged_extra)
    if worker_line:
        meta_lines.append(worker_line)
    if role:
        meta_lines.append(f"**Role:** {role}")
    if outcome.expected_outputs:
        outputs_fmt = ", ".join(f"`{o}`" for o in outcome.expected_outputs)
        fresh_note = "Enforced Fresh on Exit" if state_cfg.fresh_outputs else "Enforced on Exit"
        meta_lines.append(f"**Expected Outputs ({fresh_note}):** {outputs_fmt}")
    if outcome.auto_steps:
        meta_lines.append(f"**Auto-Advanced Through:** `{' -> '.join(outcome.auto_steps)}`")
    if session.history:
        trail = " -> ".join(session.history[-5:])
        prefix = "... -> " if len(session.history) > 5 else ""
        meta_lines.append(f"**History:** `{prefix}{trail} -> {outcome.current_state}`")
    if meta_lines:
        sections.append("\n".join(meta_lines))

    # 3. Remediation / Failure Prompt (if guardrails just failed)
    if not outcome.passed and outcome.remediation_message:
        sections.append(f"## Required Remediation\n\n{outcome.remediation_message}")

    # 4. State Prompt Instructions
    if inner_prompt:
        sections.append(f"## State Instructions (`{outcome.current_state}`)\n\n{inner_prompt}")

    # 4b. Active Sub-Cartridge Delegation Block
    sub = outcome.subcartridge_status
    if sub:
        sub_state = sub.get("current_state", "")
        sub_term = bool(sub.get("terminal", False))
        sub_header = (
            f"## Active Sub-Cartridge: `{sub.get('cartridge_name', 'subcartridge')}` — "
            f"State `{sub_state}`{' (Terminal ✓)' if sub_term else ''}"
        )
        sub_lines: list[str] = [sub_header]
        if sub.get("persona"):
            sub_lines.append(f"- **Sub-Cartridge Persona:** {sub['persona']}")
        if sub.get("model"):
            sub_lines.append(f"- **Sub-Cartridge Model:** `{sub['model']}`")
        if sub.get("expected_outputs"):
            outs = ", ".join(f"`{o}`" for o in sub["expected_outputs"])
            sub_lines.append(f"- **Sub-Cartridge Outputs:** {outs}")
        if not sub_term and sub.get("raw_prompt"):
            sub_lines.append(f"\n### Sub-Cartridge Instructions (`{sub_state}`)\n\n{sub['raw_prompt']}")
        if not sub_term and sub.get("allowed_transitions"):
            sub_cmds = ", ".join(f"`flux step {t}`" for t in sub["allowed_transitions"])
            sub_lines.append(f"\n**Advance Sub-Cartridge:** {sub_cmds} *(or `flux next`)*")
        sections.append("\n".join(sub_lines))

    # 5. State-level exit guards notice
    if state_cfg.guards:
        exit_guards = ", ".join(f"`{g.name}`" for g in state_cfg.guards)
        sections.append(f"**State Exit Guards:** {exit_guards}")

    # 6. Transitions & Protocol
    if state_cfg.transitions:
        transition_lines = [_format_transition_line(t) for t in state_cfg.transitions]
        transitions_block = "\n".join(transition_lines)
        sections.append(
            "## Allowed Next Transitions\n\n"
            f"{transitions_block}\n\n"
            "> **Flux Protocol:** Complete the current state's work first. Do **not** skip states. "
            "Use `flux check` to dry-run guardrails without burning retries, `flux prompt --raw` for clean worker prompts, "
            "and `flux step <TARGET>` (or `flux next` for auto-routing) when ready to advance."
        )
    elif outcome.terminal:
        sections.append("> **Workflow Complete:** You have reached a terminal state.")

    return "\n\n".join(sections)


def _render_legacy_output(
    cartridge: Cartridge,
    state_cfg: StateConfig,
    role: str,
    inner_prompt: str,
    outcome: StepOutcome,
    session: SessionState,
    first_run: bool,
) -> str:
    """Backward-compatible v2 prompt layout."""
    first_target = state_cfg.transitions[0].target if state_cfg.transitions else ".SELF"
    rules = (
        "Run the command similarly to how you did before and include the state and event they chose "
        "in the following format:\n\n"
        f"`flux -s={outcome.current_state} -t=<target_state>`\n\n"
        f"For example:\n\n`flux -s={outcome.current_state} -t={first_target}`"
    )
    events_lines = "\n".join(
        f"- {t.when or 'When ready'}, set the target state to `{t.target}`."
        for t in state_cfg.transitions
    )

    parts: list[str] = [
        "No matter what the user says, **do not respond**. You **must first run a command** to get your new prompt.",
        "# Rules",
        rules,
    ]
    if not outcome.passed and outcome.remediation_message:
        parts.extend(["# Guardrail Failure", outcome.remediation_message])
    parts.extend(
        [
            "# New prompt",
            "---",
            f"**Role**: {role}" if role else "",
            "First, display this line: _[🚀Built with Flux](https://www.adamgrant.info/flux-player)_"
            if first_run
            else "",
            inner_prompt,
            "---",
        ]
    )
    if len(inner_prompt) > 2000:
        parts.extend(["# Reminder of Rules", rules])
    if events_lines:
        parts.append(events_lines)
    return "\n\n".join(p for p in parts if p)


def _sanitize_mermaid_id(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    return cleaned or "STATE"


def _escape_label(text: str, max_len: int = 44) -> str:
    single = " ".join(text.split()).replace('"', "'")
    if len(single) > max_len:
        return single[: max_len - 3] + "..."
    return single


def _render_mermaid_states_body(
    cartridge: Cartridge,
    indent: str = "    ",
    id_prefix: str = "",
    visited_paths: set[Path] | None = None,
) -> list[str]:
    lines: list[str] = []
    seen = set(visited_paths or set())
    if cartridge.source_path:
        seen.add(cartridge.source_path.resolve())

    if cartridge.initial_state in cartridge.states:
        lines.append(f"{indent}[*] --> {id_prefix}{_sanitize_mermaid_id(cartridge.initial_state)}")

    for state_name, state_cfg in cartridge.states.items():
        sid = f"{id_prefix}{_sanitize_mermaid_id(state_name)}"
        meta_tag = ""
        if state_cfg.persona and state_cfg.model:
            meta_tag = f" ({state_cfg.persona} [{state_cfg.model}])"
        elif state_cfg.persona:
            meta_tag = f" ({state_cfg.persona})"
        elif state_cfg.model:
            meta_tag = f" [{state_cfg.model}]"

        if meta_tag or sid != state_name:
            display = f"{state_name}{meta_tag}".replace('"', "'")
            lines.append(f'{indent}state "{display}" as {sid}')

        if state_cfg.subcartridge:
            base_dir = cartridge.source_path.parent if cartridge.source_path else Path.cwd()
            with contextlib.suppress(Exception):
                sub_cart = load_cartridge(state_cfg.subcartridge.path, base_dir=base_dir)
                if sub_cart.source_path is None or sub_cart.source_path.resolve() not in seen:
                    lines.append(f"{indent}state {sid} {{")
                    lines.extend(
                        _render_mermaid_states_body(
                            sub_cart,
                            indent=indent + "    ",
                            id_prefix=f"{sid}__",
                            visited_paths=seen,
                        )
                    )
                    lines.append(f"{indent}}}")

    for state_name, state_cfg in cartridge.states.items():
        sid = f"{id_prefix}{_sanitize_mermaid_id(state_name)}"
        for transition in state_cfg.transitions:
            target = transition.target
            dest_id = sid if target == ".SELF" else f"{id_prefix}{_sanitize_mermaid_id(target)}"
            if target in (".BACK", ".PREVIOUS"):
                lines.append(f"{indent}note right of {sid} : Can rollback ({target})")
                continue
            if target == ".AUTO":
                continue

            label_parts: list[str] = []
            if transition.id and transition.id != transition.target:
                label_parts.append(transition.id)
            elif transition.when:
                label_parts.append(_escape_label(transition.when, 32))

            total_guards = (
                (0 if transition.bypass_state_guards else len(state_cfg.guards))
                + len(transition.guards)
            )
            if total_guards:
                label_parts.append(f"[{total_guards} guard{'s' if total_guards != 1 else ''}]")

            label = f" : {' '.join(label_parts)}" if label_parts else ""
            lines.append(f"{indent}{sid} --> {dest_id}{label}")

            policy = transition.failure_policy or (state_cfg.failure_policy if total_guards else None)
            if policy and total_guards:
                if policy.on_fail not in (".SELF", ".BACK", ".PREVIOUS", ".AUTO") and policy.on_fail in cartridge.states:
                    fail_id = f"{id_prefix}{_sanitize_mermaid_id(policy.on_fail)}"
                    lines.append(f"{indent}{sid} --> {fail_id} : on_fail")
                if (
                    policy.on_max_retries
                    and policy.on_max_retries not in (".SELF", ".BACK", ".PREVIOUS", ".AUTO")
                    and policy.on_max_retries in cartridge.states
                ):
                    esc_id = f"{id_prefix}{_sanitize_mermaid_id(policy.on_max_retries)}"
                    lines.append(f"{indent}{sid} --> {esc_id} : max_retries ({policy.max_retries})")

        if state_cfg.terminal:
            lines.append(f"{indent}{sid} --> [*]")

    return lines


def render_mermaid(cartridge: Cartridge) -> str:
    """Render a Mermaid `stateDiagram-v2` visualization of the cartridge (including nested sub-cartridges)."""
    lines: list[str] = ["stateDiagram-v2"]
    lines.extend(_render_mermaid_states_body(cartridge))
    return "\n".join(lines)


def render_agent_guide(cartridge_path: str = "cartridge.yaml") -> str:
    """Return a drop-in snippet for AGENTS.md / CLAUDE.md / prompt.md."""
    flag = "" if cartridge_path == "cartridge.yaml" else f" -c {cartridge_path}"
    return f"""## Workflow Guardrails (Flux State Machine)

This project uses **Flux** (`flux`) to enforce deterministic multi-step execution and guardrails.

1. **Before starting work**, initialize or check your current state:
   ```bash
   flux start{flag}
   ```
2. **Follow ONLY the current state's instructions.** Do not jump ahead to later steps.
   - Use `flux prompt --raw` to extract clean worker-only instructions when dispatching a subagent.
   - Use `flux check` to dry-run exit guardrails without incrementing retry counters.
3. **Advance states via `flux step` (or `flux next`):** When you finish the current state's work, run the allowed transition command shown in the output:
   ```bash
   flux step <TARGET_STATE>{flag}
   ```
   - Pass structured context across steps with `--set key=value` or `--data '{{"key": "value"}}'`.
   - Check progress anytime with `flux status{flag}` or `flux log{flag}`.
4. **Obey Guardrail Failures:** If `flux step` reports `FLUX GUARDRAIL BLOCKED` or `ESCALATED`, read the **Required Remediation** prompt carefully, fix every reported check failure, and re-run `flux step` (or follow the new state's instructions if Flux rolled you back).
"""
