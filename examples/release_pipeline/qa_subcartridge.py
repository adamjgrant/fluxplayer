"""Nested QA sub-cartridge for `examples/release_pipeline/cartridge.py`."""

from __future__ import annotations

cartridge = {
    "name": "Module QA Sub-Pipeline",
    "initial_state": "QA_LINT",
    "initial_data": {"module": 1},
    "states": {
        "QA_LINT": {
            "persona": "Static Linter",
            "model": "haiku",
            "expected_outputs": ["qa/mod-{module}-lint.md"],
            "fresh_outputs": True,
            "prompt": "Run static lint checks for Module {module} and write `qa/mod-{module}-lint.md`.",
            "transitions": [
                {
                    "target": "QA_SIGNOFF",
                    "when": "Lint report ends with VERDICT: PASS",
                    "guards": [
                        {
                            "type": "file_contains",
                            "path": "qa/mod-{module}-lint.md",
                            "contains": "VERDICT: PASS",
                            "newer_than": ["modules/mod-{module}.md"],
                        }
                    ],
                }
            ],
        },
        "QA_SIGNOFF": {
            "persona": "QA Lead",
            "model": "haiku",
            "terminal": True,
            "prompt": "Module {module} QA signed off.",
        },
    },
}
