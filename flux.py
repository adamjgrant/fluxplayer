#!/usr/bin/env python3
"""Backward-compatible wrapper around `flux_player`."""

from __future__ import annotations

from typing import Any

from flux_player.cli import main, run_cli
from flux_player.engine import FluxEngine
from flux_player.loader import export_python_to_yaml, load_cartridge, normalize_cartridge


def cli() -> int:
    return run_cli()


class Flux:
    """Legacy v2 compatibility wrapper delegating to `FluxEngine`."""

    def parse_for_path(self) -> int:
        return run_cli()

    def call_method_on_state(
        self,
        cartridge: Any,
        state: str,
        target_state: str,
        data: dict[str, Any] | None = None,
        first_run: bool = False,
    ) -> str:
        norm = normalize_cartridge(cartridge)
        engine = FluxEngine(norm, style="legacy")
        outcome = engine.step(
            target=target_state,
            expected_from_state=state,
            data_updates=data,
            stateless=True,
        )
        return outcome.rendered_output

    def start_cartridge(self, cartridge: Any) -> str:
        norm = normalize_cartridge(cartridge)
        engine = FluxEngine(norm, style="legacy")
        outcome = engine.start(reset=True, persist=False)
        return outcome.rendered_output

    def main(
        self,
        path: str | None = None,
        state: str | None = None,
        transition: str | None = None,
        data: dict[str, Any] | None = None,
        export: bool = False,
    ) -> str | None:
        if export:
            return str(export_python_to_yaml(path or "cartridge.py"))
        norm = load_cartridge(path)
        engine = FluxEngine(norm)
        if not transition:
            out = engine.start(data_updates=data).rendered_output
        else:
            out = engine.step(
                target=transition,
                expected_from_state=state,
                data_updates=data,
                stateless=(state is not None and not engine.has_session()),
            ).rendered_output
        print(out)
        return out


if __name__ == "__main__":
    main()
