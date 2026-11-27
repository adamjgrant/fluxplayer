"""Example v3 Python cartridge using `before` hooks, dynamic prompts, and Python guard functions."""

from __future__ import annotations

from typing import Any

from flux_player.models import GuardContext, GuardResult


def stamp_revision(data: dict[str, Any]) -> dict[str, Any]:
    data["revision"] = int(data.get("revision", 0)) + 1
    return data


def validate_spec_json(ctx: GuardContext) -> GuardResult:
    spec_file = ctx.working_dir / "spec.json"
    if not spec_file.is_file():
        return GuardResult("validate_spec_json", False, "Missing `spec.json` in project directory.")
    content = spec_file.read_text(encoding="utf-8")
    if '"endpoints"' not in content:
        return GuardResult("validate_spec_json", False, "`spec.json` must define an `endpoints` key.")
    return GuardResult("validate_spec_json", True, "`spec.json` includes endpoints.")


cartridge = {
    "name": "API Spec & Implementation Guardrails",
    "role": "You are an API architect who validates specs before generating handlers.",
    "initial_data": {"revision": 0},
    "states": {
        "START": {
            "before": stamp_revision,
            "prompt": lambda data: (
                f"Draft API specification revision #{data.get('revision', 1)} in `spec.json` "
                'with format `{"endpoints": [...]}`.'
            ),
            "transitions": [
                {
                    "target": "BUILD",
                    "when": "spec.json is drafted with endpoints",
                    "guards": [
                        {"type": "json_valid", "path": "spec.json", "required_keys": ["endpoints"]},
                        validate_spec_json,
                    ],
                    "fail_prompt": "Spec validation failed:\n{errors}\nFix `spec.json` and retry.",
                }
            ],
        },
        "BUILD": {
            "prompt": "Implement the endpoints specified in `spec.json`.",
            "transitions": [
                {"target": "DONE", "when": "Endpoints are implemented"},
                {"target": ".BACK", "when": "Spec needs another revision"},
            ],
        },
        "DONE": {
            "terminal": True,
            "prompt": "API spec and implementation complete (revision #{revision}).",
        },
    },
}
