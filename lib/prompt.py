"""Backward-compatible shim over `flux_player.renderer`."""

from __future__ import annotations

from typing import Any

from flux_player.loader import normalize_cartridge
from flux_player.models import SessionState, StepOutcome
from flux_player.renderer import render_step_output


def format_prompt(
    cartridge: Any,
    state: str,
    data: dict[str, Any] | None = None,
    first_run: bool = False,
) -> str:
    norm = normalize_cartridge(cartridge)
    safe_data = dict(data) if data else {}
    session = SessionState(cartridge_path="", current_state=state, data=safe_data)
    outcome = StepOutcome(
        passed=True,
        from_state=state,
        requested_target=state,
        current_state=state,
        terminal=norm.states[state].terminal,
        data=safe_data,
    )
    return render_step_output(norm, session, outcome, first_run=first_run, style="legacy")


class Prompt:
    """Legacy Prompt wrapper."""

    def __init__(
        self,
        cartridge: Any,
        state: str,
        data: dict[str, Any] | None = None,
        first_run: bool = False,
    ) -> None:
        self.cartridge = cartridge
        self.state = state
        self.data = data
        self.first_run = first_run

    def output(self) -> str:
        return format_prompt(self.cartridge, self.state, self.data, self.first_run)
